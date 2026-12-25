"""Shared integrity and retention operations (no dependencies)."""

import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

SET_NAME = re.compile(r"^\d{8}T\d{6}Z$")
# Every stamp in the name of a copy. A Garden snapshot's has two.
STAMP = re.compile(r"\d{8}[Tt]\d{6}[Zz]")
# The clocks of two hosts may differ by this much.
CLOCK_SKEW = timedelta(minutes=5)
_STARTED, _BOOT = datetime.now(UTC), time.clock_gettime(time.CLOCK_BOOTTIME)


class Damaged(ValueError):
    """Proof in the content: a digest mismatch, a corrupt stream, a file listed and not there."""


class Unaccepted(ValueError):
    """Verified in full and sound; only a rule of this version refuses it. Any exception
    that is neither this nor Damaged leaves open whether the copy is sound."""


def read_manifest(path):
    doc = json.loads(Path(path).read_text())
    if not isinstance(doc, dict):
        raise ValueError(f"{Path(path).name} is not a JSON object")
    return doc


def below(root):
    """Every path below root. rglob() would leave out a directory that cannot be read."""

    def unreadable(error):
        raise error

    for base, directories, files in os.walk(root, onerror=unreadable):
        for name in directories + files:
            yield Path(base) / name


def check_tar_end(archive):
    """tarfile takes a corrupt or a zeroed header for the end, and says nothing."""
    stream = archive.fileobj
    stream.seek(archive.offset)
    if stream.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
        raise Damaged("the tar has a corrupt header, or no end")
    rest = 0
    while block := stream.read(1024 * 1024):
        if block.count(0) != len(block):
            raise ValueError("the tar holds data after its end, or a zeroed header")
        rest += len(block)
    if rest < tarfile.BLOCKSIZE:
        raise ValueError("the tar ends within its end marker")


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_checksums(root):
    root = Path(root)
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
    if any(p.is_symlink() for p in root.rglob("*")):
        raise ValueError("symlinks forbidden")
    text = "".join(f"{sha256(p)}  {p.relative_to(root).as_posix()}\n" for p in files)
    (root / "SHA256SUMS").write_text(text)
    os.chmod(root / "SHA256SUMS", 0o600)


def verify_checksums(root):
    root = Path(root)
    seen = set()
    for line in (root / "SHA256SUMS").read_text().splitlines():
        digest, separator, name = line.partition("  ")
        rel = Path(name)
        if (
            not separator
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or not name
            or rel.is_absolute()
            or ".." in rel.parts
            or name in seen
        ):
            raise ValueError("unsafe or duplicate checksum entry")
        path = root / rel
        try:  # is_file() would call an I/O error a missing file
            regular = stat.S_ISREG(path.lstat().st_mode)
        except (FileNotFoundError, NotADirectoryError) as error:
            raise Damaged(f"missing checksum file: {name}") from error
        if any(p.is_symlink() for p in path.parents) or not regular:
            raise ValueError(f"unsafe checksum file: {name}")
        if sha256(path) != digest:
            raise Damaged(f"checksum mismatch: {name}")
        seen.add(name)
    known = {"SHA256SUMS", *seen}
    known |= {parent.as_posix() for name in seen for parent in Path(name).parents}
    for path in below(root):
        name = path.relative_to(root).as_posix()
        if name not in known:
            raise ValueError(f"not in SHA256SUMS: {name}")
    if not seen:
        raise ValueError("SHA256SUMS lists nothing")
    return seen


def utc_now():
    """The time by the one reading of the clock that this run took when it started. A
    clock that is set meanwhile cannot make two decisions of a run disagree."""
    return _STARTED + timedelta(seconds=time.clock_gettime(time.CLOCK_BOOTTIME) - _BOOT)


def dated_ahead(names, now=None):
    """Those of `names` with a stamp that lies in this host's future or is no real date.
    A clock was wrong when they were made, or is wrong now: until someone has looked, no
    copy may be deleted, as what is older than what is no longer known."""
    limit = (now or utc_now()) + CLOCK_SKEW

    def ahead(stamp):
        try:
            when = datetime.strptime(stamp.upper(), "%Y%m%dT%H%M%SZ")
        except ValueError:
            return True
        return when.replace(tzinfo=UTC) > limit

    return {name for name in names if any(map(ahead, STAMP.findall(name)))}


def recent(when, limit, now=None):
    """Whether `when` lies at most `limit` back. A time in the future is no proof of it."""
    return -CLOCK_SKEW <= (now or utc_now()) - when <= limit


def retained_names(names, daily=30, weekly=8, monthly=6):
    ordered = sorted((n for n in names if SET_NAME.fullmatch(n)), reverse=True)
    keep = set()
    for count, bucket in [
        (daily, lambda d: d.date()),
        (weekly, lambda d: d.isocalendar()[:2]),
        (monthly, lambda d: (d.year, d.month)),
    ]:
        chosen = set()
        for name in ordered:
            key = bucket(datetime.strptime(name, "%Y%m%dT%H%M%SZ"))
            if key not in chosen:
                if len(chosen) >= count:
                    break
                chosen.add(key)
                keep.add(name)
    return keep


def cleanup_incoming(root):
    """Remove only our unpublished staging directories, while caller holds its lock."""
    root = Path(root)
    if not root.exists():
        return
    for path in root.glob(".incoming-*"):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
