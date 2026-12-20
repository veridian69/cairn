"""The PostgreSQL store's pieces shared by the simulated Docker installations.

PostgreSQL is the installer's only store, so every simulated Docker
installation needs them: the pinned image a preflight records, and the file
contract of the shipped `cairn store secrets` command (0600 files the
effective user owns, created only when missing).
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

POSTGRES_IMAGE = "pgvector/pgvector@sha256:" + "b" * 64
# The pulled PostgreSQL image: no owner labels, and blitz must leave it alone.
PULLED_ID = "sha256:" + "f" * 64
SECRET_NAMES = (
    "postgres",
    "cairn_owner",
    "cairn_app",
    "cairn_backup",
    "ca.key",
    "ca.crt",
    "server.key",
    "server.crt",
)


def is_store_command(command: Sequence[str], operation: str | None = None) -> bool:
    """A one-off `docker run ... store <operation>` container."""
    if list(command[:2]) != ["docker", "run"] or "store" not in command:
        return False
    return operation is None or command[list(command).index("store") + 1] == operation


def store_secrets_directory(command: Sequence[str]) -> tuple[Path, str]:
    """The host directory bound for the store's secrets, and its mount option."""
    mounts = [
        command[index + 1] for index, value in enumerate(command) if value == "--mount"
    ]
    mount = next(m for m in mounts if "cairn-store" in m)
    return Path(mount.split("source=")[1].split(",")[0]), mount


def store_secrets(command: Sequence[str]) -> str:
    """Run `store secrets`: write each missing file 0600, as the shipped command."""
    directory, _ = store_secrets_directory(command)
    created = []
    for name in SECRET_NAMES:
        path = directory / name
        if not path.exists():
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(secrets.token_urlsafe(32) + "\n")
            created.append(name)
    return json.dumps({"status": "ok", "operation": "secrets", "created": created})


def pulled_image() -> dict[str, dict[str, Any]]:
    """The simulated daemon's entry for the pulled PostgreSQL image."""
    return {PULLED_ID: {"labels": {}, "refs": {POSTGRES_IMAGE}}}


def write_image_pins(source: Path) -> None:
    """The source checkout's deploy/images.lock, pinning POSTGRES_IMAGE."""
    (source / "deploy").mkdir(parents=True, exist_ok=True)
    (source / "deploy" / "images.lock").write_text(
        f"CAIRN_IMAGE=cairn:v1\nPOSTGRES_IMAGE={POSTGRES_IMAGE}\n"
    )
