"""The memory client and descriptors: it sends them, accepts ``advice`` on
any remember receipt and ``descriptors`` in history, and refuses either
when malformed."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from test_arrival_briefing import memory_support as memory_support
from test_memory_client import _remember_body

from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.client import MemoryClient
from cairn.client.errors import MemoryOperationFailure
from cairn.client.types import DurableObservation, PersistenceStatus
from cairn.client.validation import validate_remember_success

FACT = "77777777-7777-4777-8777-777777777777"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_real_client_round_trips_descriptors(
    tmp_path: Path, memory_support: ModuleType
) -> None:
    instance = memory_support.Instance(tmp_path)
    principal, token = instance.add_actor(segments=[])
    async with memory_support.serve(instance) as http:
        http.headers["Authorization"] = f"Bearer {token}"
        client = MemoryClient(
            http,
            scope=Scope("acme", (ScopeSegment("repository", "cairn"),)),
            classification=Classification.INTERNAL,
        )
        plain = await client.remember(
            (DurableObservation("Synthetic plain note"),), idempotency_key=uuid4()
        )
        assert plain.status is PersistenceStatus.COMMITTED
        described = await client.remember(
            (DurableObservation("Synthetic described note"),),
            idempotency_key=uuid4(),
            descriptors=(
                {
                    "subject": "a synthetic note",
                    "questions": ["What is the synthetic note about?"],
                    "identifiers": ["synthetic-note"],
                },
            ),
        )
        assert described.status is PersistenceStatus.COMMITTED
        assert described.result is not None
        # The client does not set advise, so no advice comes back.
        assert "advice" not in described.result
        fact_ids = described.result["fact_ids"]
        assert isinstance(fact_ids, tuple)
        (fact_id,) = fact_ids
        assert isinstance(fact_id, str)
        history = await client.history(UUID(fact_id))
        assert history.data["descriptors"] == (
            {
                "fact_id": fact_id,
                "principal_id": str(principal),
                "recorded_at": canonical_timestamp(instance.clock()),
                "subject": "a synthetic note",
                "questions": ("What is the synthetic note about?",),
                "identifiers": ("synthetic-note",),
            },
        )
        with pytest.raises(TypeError):
            await client.remember(
                (DurableObservation("Synthetic note"),),
                idempotency_key=uuid4(),
                descriptors=({"body": "not a descriptor"},),
            )


@pytest.mark.parametrize(
    ("advice", "valid"),
    [
        ([{"fact_id": FACT, "codes": ["descriptors_absent"]}], True),
        ([], True),
        ([{"fact_id": FACT, "codes": ["other"]}], False),
        (
            [
                {
                    "fact_id": "88888888-8888-4888-8888-888888888888",
                    "codes": ["descriptors_absent"],
                }
            ],
            False,
        ),
        ([{"fact_id": FACT}], False),
    ],
)
def test_advice_is_accepted_on_any_receipt_and_checked(
    advice: list[object], valid: bool
) -> None:
    document = _remember_body()
    cast(dict[str, object], document["result"])["advice"] = advice
    if valid:
        assert (
            validate_remember_success(document, fact_count=1, realm="cairn") == document
        )
    else:
        with pytest.raises(ValueError):
            validate_remember_success(document, fact_count=1, realm="cairn")
    plain = _remember_body()
    assert validate_remember_success(plain, fact_count=1, realm="cairn") == plain


class _Endless(httpx.AsyncByteStream):
    """A body that never ends: ``prefix``, then spaces in 4 KiB chunks,
    counting what the client pulled, so a test can tell a capped read from
    one that read on."""

    CHUNK = 4096

    def __init__(self, prefix: bytes, ceiling: int) -> None:
        self.prefix = prefix
        self.ceiling = ceiling
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.sent += len(self.prefix)
        yield self.prefix
        while self.sent < 8 * self.ceiling:
            self.sent += self.CHUNK
            yield b" " * self.CHUNK


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["committed", "replayed"])
async def test_the_largest_legal_receipt_passes_the_client_read_bound(
    outcome: str,
) -> None:
    """100 new facts, each superseding one, none with questions: the
    largest legal PostgreSQL receipt (review I1), committed and replayed
    under the same key, spaced JSON as the larger rendering."""
    import json

    from test_memory_client import SCOPE

    from cairn.client.memory import REMEMBER_SUCCESS_LIMIT

    count = 100
    facts = [f"{n:08x}-0000-4000-8000-000000000000" for n in range(1, count + 1)]
    targets = [f"{n:08x}-1111-4111-8111-111111111111" for n in range(1, count + 1)]
    document = _remember_body(outcome)
    result = cast(dict[str, object], document["result"])
    result["fact_ids"] = facts
    result["supersessions"] = [
        {"fact_id": fact, "supersedes": [target]}
        for fact, target in zip(facts, targets, strict=True)
    ]
    result["advice"] = [
        {"fact_id": fact, "codes": ["descriptors_absent"]} for fact in facts
    ]
    body = json.dumps(document).encode()
    assert 16384 < len(body) <= REMEMBER_SUCCESS_LIMIT

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body, headers={"Content-Type": "application/json"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://cairn.invalid"
    ) as http:
        client = MemoryClient(http, scope=SCOPE, classification=Classification.INTERNAL)
        receipt = await client.remember(
            tuple(DurableObservation(f"Synthetic note {n}") for n in range(count)),
            idempotency_key=uuid4(),
            supersedes=tuple((UUID(target),) for target in targets),
        )
        assert receipt.status is (
            PersistenceStatus.COMMITTED
            if outcome == "committed"
            else PersistenceStatus.REPLAYED
        )

        # A failure envelope keeps the small bound, and the read stops there.
        failure_body = _Endless(b"", 16384)

        def too_big(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, stream=failure_body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(too_big), base_url="https://cairn.invalid"
    ) as http:
        client = MemoryClient(http, scope=SCOPE, classification=Classification.INTERNAL)
        with pytest.raises(MemoryOperationFailure) as caught:
            await client.remember(
                (DurableObservation("Synthetic note"),), idempotency_key=uuid4()
            )
    assert caught.value.failure.code == "invalid_response"
    assert failure_body.sent <= 16384 + _Endless.CHUNK
