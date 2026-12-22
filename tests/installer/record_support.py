"""Complete recorded Garden state, in the shape the installer writes."""

from __future__ import annotations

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
