import pytest

from cairn.runtime.status import RuntimeStatus, StatusSnapshot

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_status_starts_not_started_and_not_ready() -> None:
    assert await RuntimeStatus().snapshot() == StatusSnapshot(
        live=True,
        started=False,
        ready=False,
        stopping=False,
    )


async def test_stopping_clears_readiness() -> None:
    status = RuntimeStatus()
    await status.mark_started()
    await status.mark_ready()
    await status.mark_stopping()

    snapshot = await status.snapshot()
    assert snapshot.stopping
    assert not snapshot.ready


@pytest.mark.parametrize("stopping", [False, True])
async def test_mark_ready_rejects_invalid_lifecycle_state(stopping: bool) -> None:
    status = RuntimeStatus()
    if stopping:
        await status.mark_started()
        await status.mark_stopping()
    with pytest.raises(RuntimeError):
        await status.mark_ready()
