"""Catalogue migration result types and strict manifest helpers."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

_MIGRATION_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*\Z")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")
_CATALOGUE_FORMAT = "cairn.catalogue/v1"


class MigrationError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"migration error: {code}")


@dataclass(frozen=True, slots=True)
class Created:
    version: int


@dataclass(frozen=True, slots=True)
class Current:
    version: int


@dataclass(frozen=True, slots=True)
class Migrated:
    """PostgreSQL's runner applied ordered steps after the baseline: from
    ``previous_version`` to ``version``, the steps' names in order."""

    previous_version: int
    version: int
    applied: tuple[str, ...]


# Callers supply their error type to keep their diagnostic codes closed.
type ErrorType = Callable[[str], Exception]


def read_manifest_document(root: Path, error: ErrorType = MigrationError) -> object:
    """``root/manifest.json`` as JSON: read whole, strict UTF-8, and any
    object holding a key twice refused."""
    try:
        manifest_bytes = (root / "manifest.json").read_bytes()
    except OSError as cause:
        raise error("migration_manifest_unavailable") from cause

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise error("invalid_manifest")
            result[key] = value
        return result

    try:
        manifest = manifest_bytes.decode("utf-8", errors="strict")
        return cast(object, json.loads(manifest, object_pairs_hook=unique_object))
    except (UnicodeDecodeError, json.JSONDecodeError) as cause:
        raise error("invalid_manifest") from cause


def valid_migration_entry(version: int, name: str, resource: str, digest: str) -> bool:
    """A manifest entry's name, resource and digest are well formed and
    agree with its version."""
    return (
        _MIGRATION_NAME.fullmatch(name) is not None
        and resource == f"{version:04d}_{name}.sql"
        and _SHA256_HEX.fullmatch(digest) is not None
    )


def read_migration_resource(
    root: Path, resource: str, error: ErrorType = MigrationError
) -> bytes:
    try:
        return (root / resource).read_bytes()
    except OSError as cause:
        raise error("migration_resource_unavailable") from cause


def decode_migration_sql(sql: bytes, error: ErrorType = MigrationError) -> str:
    try:
        return sql.decode("utf-8", errors="strict")
    except UnicodeDecodeError as cause:
        raise error("invalid_migration_sql") from cause


def check_migration_digest(
    sql: bytes, expected: bytes, error: ErrorType = MigrationError
) -> None:
    """SHA-256 over the resource's raw bytes, as read."""
    if hashlib.sha256(sql).digest() != expected:
        raise error("migration_digest_mismatch")


def check_packaged_resources(
    root: Path, listed: set[str], error: ErrorType = MigrationError
) -> None:
    """Every ``.sql`` file in ``root`` is listed, and nothing else is."""
    packaged_sql = {entry.name for entry in root.iterdir() if entry.suffix == ".sql"}
    if packaged_sql != listed:
        raise error("invalid_manifest")
