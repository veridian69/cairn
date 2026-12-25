"""Resumable, verified Garden host-layout archives."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from .core import (
    Context,
    InstallError,
    atomic_write,
    open_context,
    open_read_context,
    read_owned,
    refuse_removed_record,
    refuse_semantic_record,
    secure_directory,
    sync_regular_file,
)

if TYPE_CHECKING:
    from .workflow import GardenAdapter

# Where every managed Garden keeps its data; the snapshot is bound to the path.
_DATA_DIR = "/var/lib/garden/data"
_FIRST_VERSION = (0, 8, 0)


def _archive_tools() -> ModuleType:
    # Use the verifier shipped with this installer, not an older source record:
    # the source tree's copy, or the one the wheel bundles.
    here = Path(__file__).resolve()
    candidates = (here.parents[2] / "scripts" / "backup", here.parent / "backup_tools")
    found = [path for path in candidates if (path / "garden_common.py").is_file()]
    if not found:
        raise InstallError("Garden archive verifier is missing from this installer")
    directory = str(found[0])
    sys.path.insert(0, directory)
    try:
        return importlib.import_module("garden_common")
    finally:
        sys.path.remove(directory)


def _check(ctx: Context) -> None:
    # Refuse a removed record before open_context, as that would refuse it too.
    refuse_removed_record(ctx.state)
    refuse_semantic_record(ctx.state)
    if ctx.mode != "docker":
        raise InstallError("Garden backup needs docker mode", "invalid_arguments")
    garden = ctx.state.get("garden")
    if not isinstance(garden, dict):
        raise InstallError("No managed Garden installation to back up")
    for operation in ("upgrade", "add", "remove"):
        pending = garden.get(operation)
        if isinstance(pending, dict) and pending.get("phase") != "complete":
            command = "resume" if operation == "add" else f"garden-{operation}"
            raise InstallError(
                f"Garden {operation} is in progress; run {command} --name {ctx.name} again"
            )
    backup = garden.get("backup")
    recovering = isinstance(backup, dict) and (
        backup.get("phase") != "complete" or backup.get("retry_complete")
    )
    if not recovering and ctx.state["status"] != "verified":
        raise InstallError(
            f"Garden backup needs a verified installation; run resume --name {ctx.name} first"
        )
    source = garden.get("source")
    if isinstance(source, dict):
        _require_host_config(source.get("version"))
    # Garden installed with Cairn has no source record yet; _backup proves it.
    label = _label(ctx.name)
    if not re.fullmatch(r"[a-z0-9]{1,16}", label):
        raise InstallError(
            f"Garden backup cannot form a label from {ctx.name!r}: {label!r} is not "
            "1–16 letters/digits after removing other characters",
            "invalid_arguments",
        )


def _label(name: str) -> str:
    # Snapshot IDs use "-" as their separator, so the label keeps only [a-z0-9].
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _generations(ctx: Context, adapter: GardenAdapter) -> dict[str, str]:
    from . import workflow

    workflow._check_garden_endpoint(ctx, adapter)
    verified = ctx.state["garden"].get("verification", {})
    generations = {name: status.get("generation") for name, status in verified.items()}
    if not generations or any(
        not isinstance(value, str) or not value for value in generations.values()
    ):
        raise InstallError("Garden verification has no generation")
    return generations


def _deployment(ctx: Context) -> dict[str, Path]:
    root = ctx.root / "garden"
    files = {
        name: root / name for name in ("host.json", "tls/server.crt", "tls/server.key")
    }
    if (root / "tls/ca.crt").exists() or (root / "tls/ca.crt").is_symlink():
        files["tls/ca.crt"] = root / "tls/ca.crt"
    files["compose.yaml"] = ctx.root / "compose.yaml"
    for path in files.values():
        ctx.check_file(path)
    return files


def _digest(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise InstallError(
                "Garden archive must be an owned regular file with mode 0600"
            )
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify_archive(archive: Path, backup: dict[str, Any], tools: ModuleType) -> str:
    digest = _digest(archive)
    read_owned(archive.with_suffix(".tar.sha256"))
    doc = tools.verify_garden(archive.parent, archive.stem)
    if (
        doc["id"] != backup["snapshot_id"]
        or doc.get("config_file") != "host.json"
        or (backup["sha256"] is not None and digest != backup["sha256"])
    ):
        raise InstallError("Garden archive differs from the backup journal")
    return digest


def _publish(source: Path, destination: Path) -> None:
    os.link(source, destination)
    directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _archive(
    ctx: Context, adapter: GardenAdapter, backup: dict[str, Any], tools: ModuleType
) -> str:
    archive = Path(backup["archive"])
    sidecar = archive.with_suffix(".tar.sha256")
    # The digest is saved before publication, so a retry can recognise its tar.
    if archive.exists() or archive.is_symlink():
        if backup["sha256"] is None or _digest(archive) != backup["sha256"]:
            raise InstallError("Garden archive differs from the backup journal")
        if not (sidecar.exists() or sidecar.is_symlink()):
            with tempfile.TemporaryDirectory(
                prefix=".garden-checksum-", dir=archive.parent
            ) as temporary:
                staged_sidecar = Path(temporary) / sidecar.name
                atomic_write(
                    staged_sidecar, f"{backup['sha256']}  {archive.name}\n".encode()
                )
                _publish(staged_sidecar, sidecar)
        return _verify_archive(archive, backup, tools)
    if sidecar.exists() or sidecar.is_symlink():
        raise InstallError("Garden checksum differs from the backup journal")
    with tempfile.TemporaryDirectory(
        prefix=".garden-export-", dir=archive.parent
    ) as temporary:
        stage = Path(temporary)
        snapshot = stage / backup["snapshot_id"]
        snapshot.mkdir(mode=0o700)
        adapter.garden_export(backup["snapshot_id"], snapshot)
        members = {backup["snapshot_id"]: snapshot, **_deployment(ctx)}
        for path in sorted(snapshot.rglob("*")):
            members[
                f"{backup['snapshot_id']}/{path.relative_to(snapshot).as_posix()}"
            ] = path
        staged_tar = stage / archive.name
        with staged_tar.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            with tarfile.open(fileobj=output, mode="w") as tar:
                for member, path in members.items():
                    info = path.lstat()
                    if info.st_uid != os.getuid() or not (
                        stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
                    ):
                        raise InstallError(f"Unsafe Garden archive member: {path}")
                    entry = tar.gettarinfo(str(path), arcname=member)
                    if not (entry.isdir() or entry.isfile()):
                        raise InstallError(f"Unsafe Garden archive member: {path}")
                    entry.uid = entry.gid = 0
                    entry.uname = entry.gname = ""
                    entry.mode = 0o700 if entry.isdir() else 0o600
                    if entry.isdir():
                        tar.addfile(entry)
                    else:
                        with path.open("rb") as stream:
                            tar.addfile(entry, stream)
            output.flush()
            sync_regular_file(output.fileno())
        digest = _digest(staged_tar)
        checksum = f"{digest}  {archive.name}\n".encode()
        atomic_write(staged_tar.with_suffix(".tar.sha256"), checksum)
        _verify_archive(staged_tar, {**backup, "sha256": None}, tools)
        backup["sha256"] = digest
        ctx.save()
        # Exclusive publication cannot replace an unrelated tar or checksum.
        _publish(staged_tar, archive)
        _publish(staged_tar.with_suffix(".tar.sha256"), sidecar)
    return _verify_archive(archive, backup, tools)


def _release(version: object) -> tuple[int, ...]:
    """The version as numbers; () for one that is not a release."""
    match = re.fullmatch(
        r"v?(\d+)\.(\d+)\.(\d+)(?:\+[0-9A-Za-z.-]+)?",
        version if isinstance(version, str) else "",
    )
    return tuple(map(int, match.groups())) if match else ()


def _dotted(release: tuple[int, ...]) -> str:
    return ".".join(map(str, release))


def _require_host_config(version: object) -> None:
    if _release(version) < _FIRST_VERSION:
        raise InstallError(
            "Garden backup requires --host-config support (0.8.0); run garden-upgrade first"
        )


class _Unusable(ValueError):
    """Why an archive is refused; never holds text taken from the archive."""


def _restore_directory(ctx: Context) -> Path:
    return ctx.directory / "garden-restore"


def discard_restore(ctx: Context) -> None:
    """Delete the installer's copy of a Garden backup, if there is one."""
    path = _restore_directory(ctx)
    if os.path.lexists(path):
        try:
            shutil.rmtree(path)
        except OSError as error:
            raise InstallError(
                f"Cannot delete the installer's copy of the Garden backup, {path}: "
                f"{error.strerror}. Delete it, then repeat this command"
            ) from error


@contextmanager
def unrecorded_copy(ctx: Context) -> Iterator[None]:
    """Keep the copy read_restore makes only if the record comes to name it."""
    discard_restore(ctx)  # left by a run that was killed before its record
    try:
        yield
    except BaseException:
        if "garden" not in ctx.state:
            discard_restore(ctx)
        raise


def _copy_archive(archive: Path, directory: Path) -> str:
    """Copy archive and its sidecar into directory; the digest of the bytes copied."""
    try:
        source = os.fdopen(
            os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        )
    except OSError as error:
        raise _Unusable(f"it cannot be opened: {error.strerror}") from None
    with source:
        try:
            sidecar = read_owned(archive.with_name(archive.name + ".sha256"), 1024)
        except InstallError:
            raise _Unusable(
                "it needs its .sha256 file beside it, owned by you as well"
            ) from None
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise _Unusable("it must be your own regular file with mode 0600")
        # The copy and its unpacked files, with room left for the installer.
        need, free = 2 * info.st_size + 64 * 1024**2, shutil.disk_usage(directory).free
        if free < need:
            raise _Unusable(
                f"checking it needs {need // 1024**2 + 1} MiB free in "
                f"{directory.parent}, which has {free // 1024**2} MiB"
            )
        digest = hashlib.sha256()
        with open(directory / archive.name, "xb") as output:
            os.fchmod(output.fileno(), 0o600)
            left = info.st_size
            while left and (block := source.read(min(left, 1024 * 1024))):
                left -= len(block)
                digest.update(block)
                output.write(block)
            if left or source.read(1):
                raise _Unusable("it changed while it was copied")
            output.flush()
            sync_regular_file(output.fileno())
    atomic_write(directory / (archive.name + ".sha256"), sidecar)
    return digest.hexdigest()


def _check_database(path: Path) -> None:
    """Refuse a state.db Garden could not open; path is a disposable copy."""
    if not path.is_file():
        raise _Unusable("it has no data/state.db")
    with path.open("rb") as stream:
        sound = stream.read(16) == b"SQLite format 3\x00"
    if sound:
        try:
            with closing(sqlite3.connect(path)) as database:
                sound = database.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        except sqlite3.Error:
            sound = False
    if not sound:
        raise _Unusable("its data/state.db is not a sound SQLite database")


def read_restore(
    ctx: Context, archive: Path, options: dict[str, Any]
) -> dict[str, Any]:
    """Copy an archive into the installation's directory and check that copy whole.

    Returns what garden-add records, with the archive's principals and stream. The
    import reads the same copy, so the archive itself is not needed again.
    """
    from . import garden

    tools = _archive_tools()
    directory = _restore_directory(ctx)
    try:
        if archive.suffix != ".tar" or not tools.GARDEN.fullmatch(archive.stem):
            raise _Unusable("its name is not garden-backup-STAMP.tar")
        secure_directory(directory, private=True)
        digest = _copy_archive(archive, directory)
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            unpacked = Path(temporary)
            doc = tools.extract_garden(directory, archive.stem, unpacked)
            if doc.get("config_file") != "host.json":
                raise _Unusable("it does not come from a managed Garden")
            host = garden._document((unpacked / "host.json").read_bytes())
            _check_database(unpacked / doc["id"] / "data" / "state.db")
        gateway = host["gateway"]
        bound = gateway["auth"]
        if garden._uuid(bound["instance_id"]) != ctx.instance_id:
            raise _Unusable(
                f"its Garden belongs to Cairn instance {bound['instance_id']}, "
                f"not {ctx.instance_id}"
            )
        for field in ("scope", "classification"):
            if bound[field] != options[field]:
                raise _Unusable(
                    f"its Garden has another {field} than the Garden configuration, "
                    f"{garden._json(options[field])}"
                )
        if {doc["canonical_data_dir"], gateway["data_dir"]} != {_DATA_DIR}:
            raise _Unusable(f"its Garden did not keep its data in {_DATA_DIR}")
        taken = _release(doc["binary_version"])
        supported = _release(garden.source_version(ctx.source))
        if not _FIRST_VERSION <= taken <= supported:
            raise _Unusable(
                f"{'Garden ' + _dotted(taken) if taken else 'an unreleased Garden'} "
                f"took it; this installation's Garden is {_dotted(supported)} and "
                "accepts archives from 0.8.0 up to its own version"
            )
        principals = {
            name: garden._uuid(identifier)
            for identifier, name in gateway["principals"].items()
        }
        wanted = set(options["participants"])
        if len(principals) != len(gateway["principals"]) or set(principals) != wanted:
            raise _Unusable(
                f"its {len(gateway['principals'])} participants are not exactly those "
                f"of the Garden configuration, {', '.join(sorted(wanted))}"
            )
        # A Garden without the setting has no limits.
        stream = garden.recorded_stream(
            {"stream": host.get("stream", garden.INSTALL_RETENTION)}
        )
    except Exception as error:
        # Other errors may quote the archive, which may hold a secret.
        reason = (
            str(error)
            if isinstance(error, (_Unusable, tools.Damaged, tools.Unaccepted))
            else "it is not a valid garden-backup archive, or this installer cannot "
            f"read it ({type(error).__name__})"
        )
        raise InstallError(
            f"Garden backup {archive} cannot be used: {reason}. Nothing was changed.",
            "garden_backup_refused",
        ) from None
    return {
        "phase": "recorded",
        "archive": str(archive),
        "sha256": digest,
        "snapshot_id": doc["id"],
        "principals": principals,
        "stream": stream,
    }


def restore_copy(ctx: Context) -> Path:
    """The installer's copy of the recorded archive, as it was checked."""
    restore = ctx.state["garden"]["restore"]
    path = _restore_directory(ctx) / Path(restore["archive"]).name
    try:
        if _digest(path) == restore["sha256"]:
            return path
    except (InstallError, OSError):
        pass
    raise InstallError(
        f"The installer's copy of the Garden backup, {path}, is missing or changed. "
        f"Run garden-remove --name {ctx.name}: Cairn stays, and garden-add can then "
        "start again"
    )


def _backup(ctx: Context, output: Path) -> dict[str, Any]:
    from . import workflow

    tools = _archive_tools()
    garden = ctx.state["garden"]
    backup = garden.get("backup")
    adapter = workflow.backend(ctx)
    finishing = False
    recovery_required = False
    active = backup is not None and (
        backup["phase"] != "complete" or backup.get("retry_complete")
    )
    try:
        hooks = workflow._garden_adapter(adapter)
        if backup is None or (
            backup["phase"] == "complete" and not backup.get("retry_complete")
        ):
            if garden.get("source") is None:
                from .garden_upgrade import _source

                # As garden-upgrade's back-fill: the running Garden must
                # provably come from this Cairn source.
                _require_host_config(_source(ctx, adapter)["version"])
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            archive = output / f"garden-backup-{stamp}.tar"
            if (
                (backup is not None and backup["id"] == stamp)
                or any(item["id"] == stamp for item in garden.get("backups", []))
                or archive.exists()
                or archive.is_symlink()
                or archive.with_suffix(".tar.sha256").exists()
                or archive.with_suffix(".tar.sha256").is_symlink()
            ):
                raise InstallError(
                    "Garden archive already exists for this second; try again later"
                )
            backup = {
                "id": stamp,
                "phase": "recorded",
                "snapshot_id": None,
                "archive": str(archive),
                "sha256": None,
                "generations": None,
            }
            garden["backup"] = backup
            active = True
            ctx.save()

        def phase(value: str) -> None:
            backup["phase"] = value
            ctx.save()

        def verify_generation() -> None:
            if _generations(ctx, hooks) != backup["generations"]:
                raise InstallError(
                    "Garden generation changed during backup; retained snapshot was not deleted"
                )

        if backup["phase"] == "recorded":
            _deployment(ctx)
            if backup["generations"] is None:
                backup["generations"] = _generations(ctx, hooks)
                ctx.save()
        if backup["phase"] in {"recorded", "stopped"}:
            recovery_required = True
            hooks.garden_stop()
            phase("stopped")
        if backup["phase"] == "stopped":
            snapshot_name = f"{_label(ctx.name)}-{backup['id'].lower()}"
            snapshot_id = hooks.garden_snapshot(snapshot_name)
            match = tools.LABELLED_SNAPSHOT.fullmatch(snapshot_id)
            if (
                not match
                or match["label"] != _label(ctx.name)
                or match["export_stamp"] != backup["id"].lower()
            ):
                raise InstallError("Garden snapshot ID differs from the backup request")
            backup["snapshot_id"] = snapshot_id
            phase("snapshotted")
        if backup["phase"] in {"snapshotted", "started", "archived", "complete"}:
            recovery_required = True
            hooks.garden_start()
            verify_generation()
            recovery_required = False
            if backup["phase"] == "snapshotted":
                phase("started")
        if backup["phase"] == "started":
            backup["sha256"] = _archive(ctx, hooks, backup, tools)
            phase("archived")
        if backup["phase"] == "archived":
            archive = Path(backup["archive"])
            _verify_archive(archive, backup, tools)
            hooks.garden_snapshot_delete(backup["snapshot_id"])
            backup["at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            history = [
                item for item in garden.get("backups", []) if item["id"] != backup["id"]
            ]
            garden["backups"] = [*history, dict(backup)][-10:]
            finishing = True
            backup["phase"] = "complete"
            garden["backups"][-1]["phase"] = "complete"
        finishing = True
        backup.pop("retry_complete", None)
        ctx.state["status"] = "verified"
        ctx.state.pop("last_error", None)
        ctx.save()
        ctx.note(f"Garden backup archive: {backup['archive']}")
        return {
            "name": ctx.name,
            "status": ctx.state["status"],
            "archive": backup["archive"],
            "sha256": backup["sha256"],
        }
    except (Exception, KeyboardInterrupt) as error:
        if not active:
            raise
        interrupted = (
            isinstance(error, KeyboardInterrupt)
            or getattr(error, "code", None) == "interrupted"
        )
        if finishing:
            backup["retry_complete"] = True
        recovery = ""
        if recovery_required:
            try:
                hooks.garden_start()
            except (Exception, KeyboardInterrupt) as recovery_error:
                recovery += f"; Garden restart failed: {recovery_error}"
            try:
                verify_generation()
            except (Exception, KeyboardInterrupt) as recovery_error:
                recovery += f"; Garden recovery verification failed: {recovery_error}"
        ctx.state["status"] = "interrupted" if interrupted else "failed"
        advice = f"run garden-backup --name {ctx.name} again"
        ctx.state["last_error"] = ctx.redact(f"{error}{recovery}; {advice}")
        ctx.save()
        if recovery:
            ctx.note(ctx.redact(recovery.lstrip("; ")))
        ctx.note(advice)
        if isinstance(error, (InstallError, KeyboardInterrupt)):
            raise
        raise InstallError(f"Garden backup failed; {advice}") from error
    finally:
        workflow._close_adapter(adapter)


def run(args: argparse.Namespace, state_root: Path) -> int | dict[str, Any]:
    """Confirm the outage, then continue the durable backup journal."""
    from .cli import _absolute_safe_path, _confirm_garden_change, _required
    from .garden import warn_recorded_cidrs

    name = _required(
        args.name, "--name", "Installation name: ", non_interactive=args.non_interactive
    )
    with open_read_context(state_root, name, purpose="change") as ctx:
        warn_recorded_cidrs(ctx.state)
        _check(ctx)
    with open_context(state_root, name, purpose="change") as ctx:
        ctx.verbose = args.verbose
        args.transcript_path = ctx.directory / "commands.log"
        _check(ctx)
        backup = ctx.state["garden"].get("backup")
        pending = backup is not None and (
            backup.get("phase") != "complete" or backup.get("retry_complete", False)
        )
        default = ctx.directory / "garden-backups"
        output = _absolute_safe_path(
            args.output or (Path(backup["archive"]).parent if pending else default),
            purpose="Garden backup output",
        )
        if pending and output != Path(backup["archive"]).parent:
            raise InstallError(
                "Garden backup is in progress; rerun with the original --output"
            )
        announcements = [
            "Garden will be unavailable while its stopped data is snapshotted."
        ]
        if output == default:
            announcements.append(
                f"Backups under {default} are deleted by blitz; copy them elsewhere to retain them."
            )
        _confirm_garden_change(
            operation="garden-backup",
            announcements=announcements,
            non_interactive=args.non_interactive,
            yes=args.yes,
        )
        secure_directory(output, private=True)
        return _backup(ctx, output)
