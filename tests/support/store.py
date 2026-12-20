"""Resolve a fixture data path to its live catalogue store."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from cairn.catalogue.postgres_store import PostgresStore

_ACTIVE: dict[Path, Callable[[], PostgresStore]] = {}


class Unregistered(LookupError):
    """No fixture registered a catalogue at the requested path."""


def catalogue_store(data_path: Path) -> PostgresStore:
    found = _ACTIVE.get(Path(data_path).resolve())
    if found is None:
        raise Unregistered(f"{data_path} has no registered PostgreSQL catalogue")
    return found()


def register(data_path: Path, store: Callable[[], PostgresStore]) -> None:
    """Register a store lookup that can follow a reopen by the fixture."""
    _ACTIVE[Path(data_path).resolve()] = store


def unregister(data_path: Path) -> None:
    _ACTIVE.pop(Path(data_path).resolve(), None)
