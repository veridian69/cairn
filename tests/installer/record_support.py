"""Complete recorded Garden state, in the shape the installer writes."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Any


def garden_options(**overrides: Any) -> dict[str, Any]:
    return {
        "endpoint": "https://garden.example.test:8443/mcp",
        "port": 8443,
        "scope": {"realm": "local", "segments": []},
        "classification": "internal",
        "participants": {"val": "codex"},
        "expires_at": "2099-01-01T00:00:00.000000Z",
        **overrides,
    }


def release(version: str = "0.8.0", **overrides: Any) -> dict[str, Any]:
    return {
        "path": "/recorded/source",
        "garden_fingerprint": "f" * 64,
        "version": version,
        **overrides,
    }


def journal(operation: str, phase: str = "recorded") -> dict[str, Any]:
    """The recorded state of one Garden operation at phase."""
    if operation == "add":
        return {"phase": phase}
    if operation == "remove":
        return {"phase": "stopping", "delete_data": False}
    if operation == "backup":
        return {
            "id": "20261222T000000Z",
            "phase": phase,
            "snapshot_id": None,
            "archive": "/recorded/garden-backup-20261222T000000Z.tar",
            "sha256": None,
            "generations": None,
        }
    artefact = {"image": "owned:new", "id": "sha256:" + "b" * 64}
    return {
        "id": "11111111-1111-4111-8111-111111111111",
        "direction": "upgrade",
        "from": release(artefact={"image": "owned:old", "id": "sha256:" + "a" * 64}),
        "to": release("0.9.0", artefact=artefact),
        "phase": phase,
        "generation_before": {"val": "g1"},
        "cold_copy": None,
        "new_started": False,
        "data_choice": None,
        "aside": None,
    }


GARDEN_BACKUP = "garden-backup-20261224T010203Z"
GARDEN_SNAPSHOT = "20261224T010203Z-team-20261224t010203z"


def _database(text: str) -> bytes:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE messages (content TEXT)")
        connection.execute("INSERT INTO messages VALUES (?)", (text,))
        connection.commit()
        return connection.serialize()


GARDEN_DATABASE = _database("archived message")


def garden_archive(
    directory: Path,
    *,
    instance_id: str,
    principals: dict[str, str],
    scope: dict[str, Any] | None = None,
    classification: str = "internal",
    stream: dict[str, Any] | None = None,
    data_dir: str = "/var/lib/garden/data",
    version: str = "0.8.0",
    database: bytes | None = GARDEN_DATABASE,
) -> Path:
    """A garden-backup archive with its sidecar; principals maps ID to name."""
    host = json.dumps(
        {
            "gateway": {
                "public_endpoint": "https://garden.example.test:8443/mcp",
                "data_dir": data_dir,
                "auth": {
                    "instance_id": instance_id,
                    "scope": scope or {"realm": "local", "segments": []},
                    "classification": classification,
                },
                "principals": principals,
            },
            "stream": stream or {"max_age": "0", "max_bytes": 0},
        }
    ).encode()
    settings = json.dumps({"max_age": 0, "max_bytes": -1}).encode()
    snapshot = {
        "data/.garden-owned": b"owned",
        "data/jetstream/$G/streams/GARDEN/meta.inf": settings,
        "host.json": host,
    }
    if database is not None:
        snapshot["data/state.db"] = database
    manifest = {
        "format_version": 1,
        "id": GARDEN_SNAPSHOT,
        "binary_version": version,
        "canonical_data_dir": data_dir,
        "config_file": "host.json",
        "config_sha256": hashlib.sha256(host).hexdigest(),
        "state_schema_version": 1,
        "memory_schema_version": 1,
        "total_bytes": sum(map(len, snapshot.values())),
        "files": [
            {
                "path": path,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "mode": 0o600,
            }
            for path, content in sorted(snapshot.items())
        ],
    }
    members = {
        **{f"{GARDEN_SNAPSHOT}/{path}": raw for path, raw in snapshot.items()},
        f"{GARDEN_SNAPSHOT}/manifest.json": json.dumps(manifest).encode(),
        "host.json": host,
        "tls/server.crt": b"certificate",
        "tls/server.key": b"synthetic key",
        "compose.yaml": b"services: {}\n",
    }
    directory.mkdir(mode=0o700, exist_ok=True)
    archive = directory / f"{GARDEN_BACKUP}.tar"
    with tarfile.open(archive, "w") as tar:
        # Directories have entries of their own, as garden-backup writes them.
        parents = {str(d) for name in members for d in PurePosixPath(name).parents}
        for name in sorted(parents - {"."}):
            entry = tarfile.TarInfo(name)
            entry.type, entry.mode = tarfile.DIRTYPE, 0o700
            tar.addfile(entry)
        for name, content in members.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(content), 0o600
            tar.addfile(entry, io.BytesIO(content))
    archive.chmod(0o600)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    sidecar = archive.with_suffix(".tar.sha256")
    sidecar.write_text(f"{digest}  {archive.name}\n")
    sidecar.chmod(0o600)
    return archive
