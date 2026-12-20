"""Remove a private instance tree without losing interrupted-deletion recovery."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
from pathlib import Path

from .core import (
    Context,
    InstallError,
    atomic_write,
    secure_directory,
    state_root_guard,
)


def _mount_points() -> list[Path]:
    # st_dev alone misses bind mounts of directories on the same filesystem.
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError as error:
        raise InstallError("Cannot inspect mount boundaries for blitz") from error
    points: list[Path] = []
    for line in lines:
        fields = line.split()
        if len(fields) < 6:
            raise InstallError("Cannot parse mount boundaries for blitz")
        decoded = re.sub(
            r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4]
        )
        points.append(Path(decoded))
    return points


_MOUNT_REFUSAL = (
    "Blitz refuses a mounted directory within the instance; unmount it first"
)


def check_instance_tree(ctx: Context) -> None:
    secure_directory(ctx.directory, private=True)
    canonical = ctx.directory.resolve(strict=True)
    if any(
        point == canonical or canonical in point.parents for point in _mount_points()
    ):
        raise InstallError(_MOUNT_REFUSAL)
    # This directory was exclusively created for the named instance. Symlinks
    # belong to it, their targets do not; neither inspection nor rmtree follows them.
    for current, directories, files in os.walk(ctx.directory, followlinks=False):
        for name in [*directories, *files]:
            path = Path(current) / name
            info = path.lstat()
            if info.st_uid != os.getuid():
                raise InstallError(f"Blitz refuses a foreign-owned file: {path}")


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _restore_owner_write(path: Path) -> None:
    """Give the owner write access to every read-only directory under path.

    Go extracts a downloaded toolchain into the instance's module cache with
    0555 directories, and -modcacherw does not cover it, so rmtree would fail.
    Repair works only through directory descriptors opened without following
    symlinks, relative to their verified parent, so a concurrent swap cannot
    redirect a permission change outside the tree.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def enter(fd: int) -> list[str]:
        # Repair one directory and list its child directories by name only.
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise InstallError(f"Blitz refuses a foreign-owned directory: {path}")
        mode = stat.S_IMODE(info.st_mode)
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            os.fchmod(fd, mode | stat.S_IRWXU)
        with os.scandir(fd) as entries:
            return [e.name for e in entries if e.is_dir(follow_symlinks=False)]

    # Depth first, holding only the ancestors' descriptors: a wide directory,
    # such as Go's 256 cache shards, never exhausts the descriptor limit.
    stack: list[tuple[int, list[str]]] = []
    try:
        root = os.open(path, flags)
        try:
            stack.append((root, enter(root)))
        except BaseException:
            os.close(root)
            raise
        while stack:
            fd, pending = stack[-1]
            if not pending:
                os.close(fd)
                stack.pop()
                continue
            name = pending.pop()
            try:
                child = os.open(name, flags, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError):
                continue  # removed or replaced since listing; rmtree decides
            except OSError as error:
                if error.errno == errno.ELOOP:
                    continue  # now a symlink: rmtree unlinks, never follows
                raise
            try:
                stack.append((child, enter(child)))
            except BaseException:
                os.close(child)
                raise
    finally:
        for fd, _ in stack:
            os.close(fd)


def remove_instance_files(ctx: Context) -> None:
    root = ctx.directory.parent
    with state_root_guard(root, exclusive=True):
        check_instance_tree(ctx)
        actual = (ctx.directory / "installer.lock").lstat()
        locked = os.fstat(ctx._lock)
        if (actual.st_dev, actual.st_ino) != (locked.st_dev, locked.st_ino):
            raise InstallError("Instance lock changed; refusing blitz")
        if not shutil.rmtree.avoids_symlink_attacks:
            raise InstallError("This platform cannot safely remove an instance tree")
        journal = root / f".{ctx.name}.blitz.json"
        # Publish and fsync recovery outside the tree before deleting any of it.
        # open_context reserves the name while this journal exists and can
        # recover even after state.json and the old lock have disappeared.
        atomic_write(journal, (json.dumps(ctx.state, sort_keys=True) + "\n").encode())
        _sync(root)
        try:
            _restore_owner_write(ctx.directory)
            shutil.rmtree(ctx.directory)
            _sync(root)
            journal.unlink()
            _sync(root)
        except OSError as error:
            raise InstallError(
                f"Blitz could not finish local deletion; run blitz again. Recovery: {journal}"
            ) from error
        # Never save or log through this Context after deletion. Its old lock
        # descriptor remains open until the caller exits the context manager.
