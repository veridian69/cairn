"""Disposable Cairn instance and real ASGI driver for memory acceptance.

``Instance`` is a PostgreSQL instance: a database of its own on one server,
cloned from the template, and composed from a ``store:`` block. In a pytest
run the database is the test's (``support.memory_catalogue``); outside one,
the real-work demo (``scripts/real_work_demo/run.py``) and the Garden
integration fixture (``garden/integration/cairn_fixture.py``) build theirs
inside ``support.disposable.disposable_instances``. Its rows are seeded,
and read back, through ``Instance.write`` and ``Instance.rows``
(``support.catalogue_rows``, as the conformance harness).
"""

import json
import threading
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID, uuid4

from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from cairn.authority.credentials import mint_token
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.runtime.composition import build_application

REALM = "acme"
REPO = {"kind": "repository", "identifier": "cairn"}
SCOPE: dict[str, object] = {"realm": REALM, "segments": [REPO]}
NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Instance:
    """One instance on PostgreSQL: in a pytest test, or outside one inside
    ``support.disposable.disposable_instances``."""

    # ``support.memory_catalogue`` marks the tests that reach this class.
    on_postgres: ClassVar[bool] = True

    def __init__(self, root: Path, *, attic: bool = True) -> None:
        from support.memory_catalogue import current
        from support.served import configured

        self.clock = Clock()
        self.catalogue = current()
        self.handle: Any = None
        instance_id = uuid4()
        self.name = self.catalogue.create_at(root / "data", instance_id, self.clock())
        self.config = configured(self.catalogue, self.name, instance_id, attic=attic)
        with self.write() as con:
            con.execute(
                "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)",
                (REALM, canonical_timestamp(self.clock())),
            )
            con.execute(
                "INSERT INTO audit_heads (chain_kind, chain_identity, last_sequence, last_hash) VALUES ('realm', ?, 0, ?)",
                (REALM, bytes(32)),
            )

    @property
    def data_path(self) -> Path:
        """The catalogue's name: on PostgreSQL an empty directory that
        ``write``, ``rows`` and ``support.store.catalogue_store`` map to
        the instance's database."""
        return self.config.paths.data

    def write(self) -> AbstractContextManager[Any]:
        """One transaction for rows of the test's own, committed when the
        block ends; ``?`` parameters (``support.catalogue_rows.write``)."""
        from support import catalogue_rows

        return catalogue_rows.write(self.data_path)

    def rows(self, sql: str, parameters: Any = ()) -> list[tuple[Any, ...]]:
        """Every row of one read, as tuples (``support.catalogue_rows``)."""
        from support import catalogue_rows

        return catalogue_rows.rows(self.data_path, sql, parameters)

    def tables(self) -> list[str]:
        """The application's tables, by name (``support.catalogue_rows``)."""
        from support import catalogue_rows

        return catalogue_rows.tables(self.data_path)

    def add_actor(
        self,
        *,
        operations: list[str] | None = None,
        segments: list[dict[str, str]] | None = None,
        read_clearance: str = "restricted",
        label: str | None = None,
    ) -> tuple[UUID, str]:
        principal, credential, grant = uuid4(), uuid4(), uuid4()
        minted = mint_token(credential, lambda count: bytes(range(count)))
        ts = canonical_timestamp(self.clock())
        with self.write() as con:
            for sql, parameters in _actor_rows(
                principal,
                credential,
                grant,
                minted.verifier,
                ts,
                operations=operations,
                segments=segments,
                read_clearance=read_clearance,
                label=label,
            ):
                con.execute(sql, parameters)
        return principal, minted.text

    def deliver_evidence(self) -> None:
        """Deliver the evidence outbox to the Attic once, deterministically,
        standing in for the delivery loop. On PostgreSQL through the served
        application's own handle, so under its lease, into the Attic table
        (``PostgresAttic``), as the conformance harness's ``drain_evidence``."""
        from support.served import driving

        from cairn.evidence.pg_attic import PostgresAttic

        assert self.handle is not None, "evidence is delivered for a served instance"
        transactions = CatalogueTransactions(
            self.handle,
            writer_gate=threading.Lock(),
            clock=self.clock,
            uuid_factory=uuid4,
        )
        with driving(self.handle):
            deliver_evidence_outbox(
                transactions, PostgresAttic(transactions), clock=self.clock
            )

    def application(self) -> FastAPI:
        """One application, composed from the ``store:`` block, owning the
        database itself: the fixture's own store is handed over first
        (``Catalogue.hand_over``)."""
        from support.served import composed

        self.catalogue.hand_over(self.name)
        application, self.handle = composed(
            self.catalogue,
            self.name,
            lambda: build_application(self.config, clock=self.clock),
        )
        return application


def _actor_rows(
    principal: UUID,
    credential: UUID,
    grant: UUID,
    verifier: Any,
    ts: str,
    *,
    operations: list[str] | None,
    segments: list[dict[str, str]] | None,
    read_clearance: str,
    label: str | None,
) -> list[tuple[str, tuple[Any, ...]]]:
    """The principal, credential and grant that ``add_actor`` writes."""
    return [
        (
            "INSERT INTO principals (principal_id, kind, label, created_at) VALUES (?, ?, ?, ?)",
            (
                str(principal),
                "workload",
                "actor-" + str(principal) if label is None else label,
                ts,
            ),
        ),
        (
            "INSERT INTO credentials (credential_id, principal_id, verifier, created_at, expires_at) VALUES (?, ?, ?, ?, NULL)",
            (str(credential), str(principal), verifier, ts),
        ),
        (
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, operations, read_clearance, write_classifications, delegable_operations, issued_by, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                str(grant),
                str(principal),
                REALM,
                json.dumps(
                    [
                        {"id": s["identifier"], "kind": s["kind"]}
                        for s in ([REPO] if segments is None else segments)
                    ],
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                json.dumps(
                    sorted(
                        ["ingest", "retrieve", "promote", "invalidate"]
                        if operations is None
                        else operations
                    ),
                    separators=(",", ":"),
                ),
                read_clearance,
                '["internal","public","restricted"]',
                canonical_timestamp(datetime(2040, 1, 1, tzinfo=UTC)),
                ts,
            ),
        ),
    ]


@asynccontextmanager
async def serve(instance: Instance) -> AsyncIterator[AsyncClient]:
    from support.served import driving

    application = instance.application()
    async with LifespanManager(application):
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://127.0.0.1"
        ) as http:
            with driving(instance.handle):
                yield http


class Api:
    def __init__(self, http: AsyncClient, token: str, transport: str = "rest") -> None:
        self.http, self.token, self.transport = http, token, transport

    async def call(
        self, name: str, body: dict[str, Any], *, key: str | None = None
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if self.transport == "rest":
            if key is not None:
                headers["Idempotency-Key"] = key
            response = await self.http.post(
                f"/memory/v2/{name}", json=body, headers=headers
            )
            result = response.json()
        else:
            arguments = dict(body)
            if key is not None:
                arguments["idempotency_key"] = key
            response = await self.http.post(
                "/memory/v2/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            frame = response.json()
            if "error" in frame:
                result = frame["error"]["data"]
            else:
                result = json.loads(frame["result"]["content"][0]["text"])
        assert isinstance(result, dict)
        return result

    async def remember(
        self, body: str, *, key: str | None = None, **extra: Any
    ) -> dict[str, Any]:
        return await self.call(
            "remember",
            {
                "scope": SCOPE,
                "classification": "internal",
                "facts": [{"body": body}],
                **extra,
            },
            key=str(uuid4()) if key is None else key,
        )
