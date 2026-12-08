"""The error boundaries that must not move when the verifier takes a store
(plan slice 3, PR D, Task D1 Step 1), on SQLite, and ``describe()``.

Each test fails if its boundary moves: a failure to open stays
``catalogue_unavailable``; a malformed packaged migration stays
``packaged_migrations_invalid``; a store failure while the expected schema
is built stays ``catalogue_invalid`` and a failure reading the live history
stays ``migration_history_invalid``; the rebuild maps every failure to open
or write, the lease's included, to ``catalogue_unavailable``. Each is
checked through the config entry point and through the shared body.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from cairn.catalogue import sqlite_verifier
from cairn.catalogue.migration import _PACKAGED_MIGRATIONS, migrate_catalogue
from cairn.catalogue.sqlite import APPLICATION_ID, CURRENT_SCHEMA_VERSION
from cairn.catalogue.sqlite_store import SqliteStore
from cairn.catalogue.store import StoreError, StoreIdentity
from cairn.catalogue.verification import (
    VerificationError,
    _rebuild_scope_index,
    rebuild_scope_index_store,
    verify_catalogue,
    verify_store,
)
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig
from cairn.runtime.lease import DataDirectoryLease

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)


def _config(data_path: Path) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
    )


def _code(call: object, *arguments: object) -> str:
    assert callable(call)
    with pytest.raises(VerificationError) as caught:
        call(*arguments)
    return caught.value.code


@pytest.fixture
def created(tmp_path: Path) -> CairnConfig:
    config = _config(tmp_path)
    migrate_catalogue(config, lambda: NOW)
    return config


def test_a_catalogue_that_cannot_be_opened_is_unavailable(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert _code(verify_catalogue, config) == "catalogue_unavailable"
    store = SqliteStore(tmp_path)
    assert _code(verify_store, store, INSTANCE_ID) == "catalogue_unavailable"


def test_a_malformed_packaged_migration_is_packaged_migrations_invalid(
    created: CairnConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packaged = tmp_path / "packaged"
    shutil.copytree(_PACKAGED_MIGRATIONS, packaged)
    last = sorted(packaged.glob("*.sql"))[-1]
    last.write_text(last.read_text(encoding="utf-8") + "\n-- altered\n", "utf-8")
    monkeypatch.setattr(sqlite_verifier, "_PACKAGED_MIGRATIONS", packaged)

    assert _code(verify_catalogue, created) == "packaged_migrations_invalid"
    store = SqliteStore(created.paths.data)
    assert _code(verify_store, store, INSTANCE_ID) == "packaged_migrations_invalid"


def test_a_store_failure_building_the_expected_schema_is_catalogue_invalid(
    created: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object) -> None:
        raise StoreError("the reference database could not be built")

    monkeypatch.setattr(sqlite_verifier, "expected_schema", refuse)
    assert _code(verify_catalogue, created) == "catalogue_invalid"
    store = SqliteStore(created.paths.data)
    assert _code(verify_store, store, INSTANCE_ID) == "catalogue_invalid"


def test_a_failure_reading_the_live_history_is_migration_history_invalid(
    created: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object) -> None:
        raise StoreError("the live identity could not be read")

    # Not read_schema: the expected schema is read with it too.
    monkeypatch.setattr(sqlite_verifier, "read_schema_identity", refuse)
    assert _code(verify_catalogue, created) == "migration_history_invalid"
    store = SqliteStore(created.paths.data)
    assert _code(verify_store, store, INSTANCE_ID) == "migration_history_invalid"


def test_the_rebuild_maps_a_held_lease_to_catalogue_unavailable(
    created: CairnConfig,
) -> None:
    held = DataDirectoryLease(created.paths.data, INSTANCE_ID)
    held.acquire()
    try:
        assert _code(_rebuild_scope_index, created) == "catalogue_unavailable"
    finally:
        held.release()
    assert _rebuild_scope_index(created).event_count == 0


def test_the_rebuild_maps_a_store_failure_to_catalogue_unavailable(
    tmp_path: Path, created: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = _config(tmp_path / "absent")
    assert _code(_rebuild_scope_index, absent) == "catalogue_unavailable"
    store = SqliteStore(tmp_path / "absent")
    assert _code(rebuild_scope_index_store, store, INSTANCE_ID) == (
        "catalogue_unavailable"
    )

    def refuse(*_: object) -> None:
        raise StoreError("the engine check could not run")

    # A store failure inside the rebuild's transaction is the rebuild's
    # catalogue_unavailable, not the verifier's catalogue_invalid.
    monkeypatch.setattr(sqlite_verifier, "check_engine", refuse)
    assert _code(_rebuild_scope_index, created) == "catalogue_unavailable"
    store = SqliteStore(created.paths.data)
    assert _code(rebuild_scope_index_store, store, INSTANCE_ID) == (
        "catalogue_unavailable"
    )


def test_describe_reports_the_sqlite_identity(created: CairnConfig) -> None:
    identity = SqliteStore(created.paths.data).describe()
    assert identity == StoreIdentity(
        backend="sqlite",
        schema_version=CURRENT_SCHEMA_VERSION,
        store_marker=APPLICATION_ID,
        instance_id=str(INSTANCE_ID),
    )
    with pytest.raises(AttributeError):
        identity.backend = "postgres"  # type: ignore[misc]


def test_describe_reports_what_is_stored_without_judging_it(
    created: CairnConfig,
) -> None:
    from cairn.catalogue.sqlite import CATALOGUE_FILENAME

    path = created.paths.data / CATALOGUE_FILENAME
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA application_id = 7")
        connection.execute("PRAGMA user_version = 99")
    finally:
        connection.close()
    identity = SqliteStore(created.paths.data).describe()
    assert (identity.store_marker, identity.schema_version) == (7, 99)


def test_describe_on_an_absent_catalogue_is_a_store_error(tmp_path: Path) -> None:
    with pytest.raises(StoreError):
        SqliteStore(tmp_path).describe()
