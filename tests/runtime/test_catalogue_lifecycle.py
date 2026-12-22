import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from asgi_lifespan import LifespanManager
from support.memory_catalogue import hand_over, store_for
from support.postgres import PostgresDatabase
from support.served import lease_free, store_block

import cairn.runtime.composition as composition
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.verification import (
    VerificationReport,
    verify_store,
)
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig, StoreConfig
from cairn.runtime.lease import LeaseError

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)


def _config(data_path: Path, store: StoreConfig) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
        store=store,
    )


@pytest.mark.postgres
def test_exact_catalogue_becomes_ready_and_keeps_verified_state(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, store_for(tmp_path, INSTANCE_ID, NOW))
    application = composition.build_application(config)

    async def exercise() -> tuple[int, dict[str, str], VerificationReport, bool]:
        async with LifespanManager(application):
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                response = await client.get("/health/ready")
            state = application.state.catalogue_state
            return response.status_code, response.json(), state.report, state.closed

    status_code, body, report, closed = asyncio.run(exercise())

    assert status_code == 200
    assert body == {"status": "ready"}
    assert report.instance_id == INSTANCE_ID
    assert not closed
    assert application.state.catalogue_state.closed


@pytest.mark.postgres
def test_catalogue_verification_runs_outside_the_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, store_for(tmp_path, INSTANCE_ID, NOW))
    loop_thread = threading.get_ident()
    verification_threads: list[int] = []
    real_verify = verify_store

    def observe(
        target: PostgresStore, instance_id: UUID, **options: Any
    ) -> VerificationReport:
        verification_threads.append(threading.get_ident())
        return real_verify(target, instance_id, **options)

    monkeypatch.setattr(composition, "verify_store", observe)
    application = composition.build_application(config)

    async def exercise() -> None:
        async with LifespanManager(application):
            pass

    asyncio.run(exercise())

    assert verification_threads
    assert verification_threads[0] != loop_thread


@pytest.mark.postgres
def test_absent_postgres_catalogue_fails_startup_and_releases_lease(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    config = _config(tmp_path, store_block(postgres_empty_database, tmp_path))
    application = composition.build_application(config)

    async def exercise() -> None:
        with pytest.raises(LeaseError) as caught:
            async with LifespanManager(application):
                pytest.fail("startup admitted an empty database")
        assert (caught.value.code, caught.value.detail) == (
            "data_unavailable",
            "catalogue_not_migrated",
        )

    asyncio.run(exercise())
    lease_free(postgres_empty_database)


@pytest.mark.postgres
def test_shutdown_closes_catalogue_state_before_releasing_postgres_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, store_for(tmp_path, INSTANCE_ID, NOW))
    application = composition.build_application(config)
    real_release = PostgresLease.release
    observed: list[bool] = []

    def release(lease: PostgresLease) -> None:
        observed.append(application.state.catalogue_state.closed)
        real_release(lease)

    monkeypatch.setattr(PostgresLease, "release", release)

    async def exercise() -> None:
        async with LifespanManager(application):
            assert not application.state.catalogue_state.closed
            assert observed == []

    asyncio.run(exercise())
    assert observed == [True]
    hand_over(tmp_path)
