"""The single place tests choose the catalogue backend.

Every test builds its ``CatalogueStore`` here, so a later slice can
parametrise the backend in one spot. While ``support.catalogue_fixture``'s
``catalogue`` fixture is active, the data path of every catalogue it has
created or copied maps to the fixture's store for that catalogue, on either
backend, from the moment the catalogue exists: a helper that builds its own
store from a path gets the fixture's, never a SQLite store for a PostgreSQL
catalogue's empty directory.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from cairn.catalogue.sqlite_store import SqliteStore
from cairn.catalogue.store import CatalogueStore

_ACTIVE: dict[Path, Callable[[], CatalogueStore]] = {}


def catalogue_store(data_path: Path) -> CatalogueStore:
    found = _ACTIVE.get(Path(data_path).resolve())
    return found() if found is not None else SqliteStore(data_path)


def register(data_path: Path, store: Callable[[], CatalogueStore]) -> None:
    """``catalogue_store(data_path)`` returns what ``store`` returns, asked
    each time, until ``unregister``."""
    _ACTIVE[Path(data_path).resolve()] = store


def unregister(data_path: Path) -> None:
    _ACTIVE.pop(Path(data_path).resolve(), None)
