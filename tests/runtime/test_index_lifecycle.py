"""Composition closes the index adapter it built, and only that one.

``close()`` stays off the P-38 port deliberately. Lifecycle is
composition's business, and composition is the only place that
constructs the adapter, so it is also the only place that needs to know
what closing means. It leaves injected adapters alone. It builds no index
when semantics are disabled.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from asgi_lifespan import LifespanManager
from support.memory_catalogue import store_for

import cairn.runtime.composition as composition
from cairn.authority.memory import CairnMemory
from cairn.projection.adapter import (
    FactProjected,
    IndexAdapter,
    ProjectedFactState,
    ProjectionFailed,
)
from cairn.projection.memory import MemoryIndex
from cairn.runtime.composition import build_application
from cairn.runtime.config import (
    CairnConfig,
    HttpConfig,
    PathConfig,
    StoreConfig,
)

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 10, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize("kind", ["hostile", "memory", "absent"])
def test_frozen_port_fake_never_has_capability_attributes_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    class Hostile(RecordingIndex):
        @property
        def memory_evidence_source(self) -> object:
            raise AssertionError("composition must not duck-type the frozen port")

    adapters: dict[str, IndexAdapter | None] = {
        "hostile": Hostile(),
        "memory": MemoryIndex(),
        "absent": None,
    }
    selected = adapters[kind]
    captured: list[Any] = []
    original = CairnMemory

    def memory(*args: Any, **kwargs: Any) -> Any:
        captured.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(composition, "CairnMemory", memory)
    build_application(_offline_config(tmp_path, mode="test"), index_adapter=selected)
    assert captured[0]["semantic_evidence"] is None


@pytest.mark.parametrize("mode", ["test", "production"])
def test_semantic_off_builds_no_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Without semantics, composition uses no index or provider credential."""
    captured: list[Any] = []
    original = CairnMemory

    def memory(*args: Any, **kwargs: Any) -> Any:
        captured.append(kwargs)
        return original(*args, **kwargs)

    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected provider credential read")

    monkeypatch.setattr(composition, "CairnMemory", memory)
    monkeypatch.setattr(composition, "_read_credential", never)
    build_application(_offline_config(tmp_path, mode=mode), clock=lambda: NOW)
    assert captured[0]["index"] is None
    assert captured[0]["semantic_evidence"] is None


class RecordingIndex:
    """An adapter with a lifecycle: counts the closes it receives."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.closes = 0
        self.close_requests = 0

    def request_close(self) -> None:
        self.close_requests += 1

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        return FactProjected()

    def project_many(
        self, states: tuple[ProjectedFactState, ...]
    ) -> tuple[FactProjected | ProjectionFailed, ...]:
        return tuple(self.project(state) for state in states)

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> tuple[UUID, ...]:
        return ()

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        return None

    def close(self) -> None:
        self.closes += 1


def _config(
    data_path: Path, store: StoreConfig, *, mode: str = "production"
) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode=mode,  # type: ignore[arg-type]
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
        store=store,
    )


def _offline_config(data_path: Path, *, mode: str) -> CairnConfig:
    password_file = data_path / "store-password"
    password_file.write_text("test-password\n", encoding="utf-8")
    password_file.chmod(0o600)
    return _config(
        data_path,
        StoreConfig(
            host="127.0.0.1",
            port=5432,
            database="cairn",
            user="cairn_app",
            password_file=password_file,
            sslmode="disable",
        ),
        mode=mode,
    )


@pytest.mark.anyio
@pytest.mark.postgres
async def test_an_injected_adapter_is_never_closed(tmp_path: Path) -> None:
    """The seam hands composition someone else's object — conformance
    builds adapters it inspects after the application is gone. Closing
    what it did not build would be composition reaching outside its own
    lifetime."""
    injected = RecordingIndex()
    config = _config(tmp_path, store_for(tmp_path, INSTANCE_ID, NOW))

    application = build_application(config, clock=lambda: NOW, index_adapter=injected)
    async with LifespanManager(application):
        pass

    assert injected.closes == 0
