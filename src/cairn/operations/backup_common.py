"""The manifest name, the audit boundary and member records, the bundle
directory and the backup refusal type for PostgreSQL backup and restore."""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

MANIFEST_FILENAME = "manifest.json"
_BUNDLE_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"


class BackupError(Exception):
    """A bundle directory refused: ``output_unavailable`` or
    ``bundle_exists``, which the PostgreSQL backup reports as its own."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"backup error: {code}")


@dataclass(frozen=True, slots=True)
class AuditChainHead:
    chain_kind: str
    chain_identity: str
    sequence: int
    head_digest: str


@dataclass(frozen=True, slots=True)
class BundleMember:
    name: str
    byte_count: int
    sha256: str


def _create_bundle_directory(
    output_path: Path,
    instance_id: UUID,
    created_at: datetime,
) -> Path:
    timestamp = created_at.astimezone(UTC).strftime(_BUNDLE_TIMESTAMP_FORMAT)
    bundle_path = output_path / f"cairn-backup-{instance_id}-{timestamp}"
    try:
        bundle_path.mkdir()
    except FileExistsError as error:
        raise BackupError("bundle_exists") from error
    except OSError as error:
        raise BackupError("output_unavailable") from error
    return bundle_path


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
