"""A key conflict stores no digest of the command it refuses.

The conflict is decided before the custody screen reads the command, so a
digest in its event would let a reader confirm a guessed text (I-31). The
refused addressing fields are covered by the leak sweep.
"""

import hashlib
from pathlib import Path
from typing import Any

import pytest
from conftest import REPO, Instance, ingest_body, serve
from support import catalogue_scan
from support.catalogue_fixture import Catalogue

from cairn.catalogue.transactions import CatalogueTransactions

KEY = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
SECRET = "AKIA" + "IOSFODNN7EXAMPLQ"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "text", [SECRET, "The gate code is 4921."], ids=["secret", "guessable"]
)
@pytest.mark.parametrize("operation", ["ingest", "invalidate"])
async def test_a_key_conflict_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
    operation: str,
    text: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digests: list[bytes] = []
    original = CatalogueTransactions.mutate_idempotent

    def spy(self: CatalogueTransactions, *args: Any, **kwargs: Any) -> Any:
        digests.append(kwargs["command_digest"])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CatalogueTransactions, "mutate_idempotent", spy)
    instance = Instance(tmp_path, "KEY-CONFLICT", catalogue=catalogue)
    token = instance.add_actor(segments=[REPO], operations=["ingest", "invalidate"])

    async with serve(instance, transport) as running:
        client = running.client
        first = await client.ingest(
            ingest_body(), credential=token, idempotency_key=KEY
        )
        assert first.result is not None, first.text
        if operation == "ingest":
            refused = await client.ingest(
                ingest_body(facts=[{"body": text}]),
                credential=token,
                idempotency_key=KEY,
            )
        else:
            facts = first.result["fact_ids"]
            done = await client.invalidate(
                {"fact_ids": facts, "reason": "replaced"},
                credential=token,
                idempotency_key=KEY,
            )
            assert done.succeeded, done.text
            refused = await client.invalidate(
                {"fact_ids": facts, "reason": text},
                credential=token,
                idempotency_key=KEY,
            )

    assert refused.failure_code == "idempotency_conflict"
    event = instance.events("realm")[-1]
    assert event["reason_code"] == "idempotency_conflict"
    assert event["action_code"] == operation
    assert event["idempotency_key"] == KEY
    assert event["command_digest"] is None

    stored = catalogue_scan.scan(instance.data_path)
    captured = capsys.readouterr()
    logs = captured.out + captured.err
    assert "correlation_id" in logs, "no log was captured"
    # The control: the scan does find a digest that is stored.
    assert stored.find(digests[0].hex())
    for digest in (digests[-1], hashlib.sha256(text.encode()).digest()):
        assert stored.find(digest, digest.hex()) == []
        assert digest.hex() not in logs
        assert digest.hex() not in refused.text
    instance.catalogue.verify(instance.name, instance.instance_id)
