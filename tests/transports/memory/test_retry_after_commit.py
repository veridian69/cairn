"""An unexpected failure once the caller's write is committed, or may be,
answers ``internal_error`` with the ``same-request`` retry class, and a repeat
with the same idempotency key leaves the write stored once. Any other
``internal_error`` keeps ``never``: a failure before the commit, one after a
commit that is only an audit event, and every operation without a key.

The writing operations come from both operation tables, so that a new one
without a request here fails the suite.
"""

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from memory_support import REALM, REPO, SCOPE, Api, Instance, serve
from test_realm_hiding import requests

from cairn.catalogue import postgres_store
from cairn.catalogue import transactions as transaction_layer
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import (
    StoreCommitUnknown,
    StoreUnavailable,
    StoreWriteConnection,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import (
    REQUEST_COMMIT,
    CatalogueTransactions,
    MutationOutcome,
    Rejected,
)
from cairn.transports.memory.operations import OPERATIONS as MEMORY
from cairn.transports.v1.operations import OPERATIONS as V1
from cairn.transports.v1.operations import OperationEntry

ENTRIES = (*V1, *MEMORY)
MUTATIONS = [entry for entry in ENTRIES if entry.mutation]
# ``instance`` commits nothing, so nothing can fail after its commit.
READS = [entry for entry in ENTRIES if not entry.mutation and entry.tool != "instance"]
SECRET_TEXT = "private failure text"
Body = dict[str, Any]


def _id(value: object) -> str:
    return value.path if isinstance(value, OperationEntry) else str(value)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _entry(path: str) -> OperationEntry:
    (entry,) = (entry for entry in ENTRIES if entry.path == path)
    return entry


class Caller:
    """One actor on every surface: ``/v1`` and memory, by REST and MCP."""

    def __init__(self, http: AsyncClient, token: str, transport: str) -> None:
        self.http, self.token, self.transport = http, token, transport

    async def call(self, entry: OperationEntry, body: Body, key: str | None) -> Body:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if self.transport == "rest":
            if key is not None:
                headers["Idempotency-Key"] = key
            response = await self.http.post(entry.path, json=body, headers=headers)
            document = response.json()
            if document.get("failure", {}).get("code") == "internal_error":
                assert response.status_code == 500
        else:
            arguments = body if key is None else {**body, "idempotency_key": key}
            response = await self.http.post(
                entry.path.rsplit("/", 1)[0] + "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": entry.tool, "arguments": arguments},
                },
            )
            document = json.loads(response.json()["result"]["content"][0]["text"])
        assert SECRET_TEXT not in response.text
        assert isinstance(document, dict)
        return document

    async def commit(self, path: str, body: Body) -> Body:
        value = await self.call(_entry(path), body, str(uuid4()))
        assert value.get("outcome") == "committed", (path, value)
        result = value["result"]
        assert isinstance(result, dict)
        return result


def _assert_internal(document: Body, retry: str) -> None:
    failure = document["failure"]
    assert set(failure) == {"code", "message", "retry", "correlation_id"}
    assert failure["code"] == "internal_error", document
    assert failure["message"] == "The request could not be completed."
    assert failure["retry"] == retry, document


def _actor(instance: Instance) -> str:
    """Root standing over the realm: data, audit reads and administration."""
    principal, token = instance.add_actor(
        operations=["audit-read", "ingest", "invalidate", "promote", "retrieve"],
        segments=[],
    )
    with instance.write() as con:
        con.execute(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, "
            "delegable_operations, issued_by, expires_at, created_at) VALUES "
            "(?, ?, ?, '[]', '[\"grant-manage\"]', 'restricted', "
            '\'["internal","public","restricted"]\', \'["ingest"]\', NULL, ?, ?)',
            (
                str(uuid4()),
                str(principal),
                REALM,
                canonical_timestamp(datetime(2040, 1, 1, tzinfo=UTC)),
                canonical_timestamp(instance.clock()),
            ),
        )
    return token


async def _v1_bodies(caller: Caller) -> dict[str, Body]:
    ingest = {
        "scope": SCOPE,
        "classification": "internal",
        "source_type": "agent-claim",
        "facts": [{"body": "The deploy pipeline uses kaniko."}],
        "evidence_payload": "The build log names kaniko.",
    }
    saved = await caller.commit("/v1/ingest", ingest)
    fact, evidence = saved["fact_ids"][0], saved["evidence_id"]
    principal_body = {"realm_id": REALM, "kind": "workload", "label": "deploy-bot"}
    principal = (await caller.commit("/v1/create-principal", principal_body))[
        "principal_id"
    ]
    issue = {"realm_id": REALM, "principal_id": principal}
    credential = (await caller.commit("/v1/issue-credential", issue))["credential_id"]
    grant_body = {
        "realm_id": REALM,
        "grant": {
            "principal_id": principal,
            "realm_id": REALM,
            "segments": [REPO],
            "operations": ["ingest"],
            "read_clearance": "internal",
            "write_classifications": ["internal"],
            "expires_at": "2030-01-01T00:00:00+00:00",
        },
    }
    grant = (await caller.commit("/v1/create-grant", grant_body))["grant_id"]
    return {
        "ingest": ingest,
        "promote": {
            "fact_ids": [fact],
            "evidence": {"evidence_id": evidence},
            "reason": "Checked against the build log",
        },
        "invalidate": {"fact_ids": [fact], "reason": "Out of date"},
        "create-principal": {**principal_body, "label": "second-bot"},
        "issue-credential": issue,
        "revoke-credential": {
            "realm_id": REALM,
            "credential_id": credential,
            "reason_code": "superseded",
        },
        "create-grant": grant_body,
        "revoke-grant": {
            "realm_id": REALM,
            "grant_id": grant,
            "reason_code": "rotation_complete",
        },
        "read-audit-events": {"realm_id": REALM, "scope_prefix": []},
        "read-evidence": {"scope": SCOPE, "evidence_id": evidence},
        "retrieve": {"scope": SCOPE, "query": "kaniko", "budget": 65536},
    }


async def _memory_bodies(caller: Caller) -> dict[str, Body]:
    bodies = await requests(Api(caller.http, caller.token, caller.transport))
    turn = bodies["turn-begin"]
    observed = {"response": "Done", "observations": [{"body": "The port is 8123."}]}
    ready = {**turn, "turn_id": str(uuid4()), "attempt_id": str(uuid4())}
    await caller.commit("/memory/v2/turn-begin", ready)
    await caller.commit("/memory/v2/turn-prepare", {**ready, **observed})
    return {
        **bodies,
        "session-open": {**bodies["session-open"], "session_id": str(uuid4())},
        "turn-begin": {
            **turn,
            "turn_id": str(uuid4()),
            "attempt_id": str(uuid4()),
        },
        "turn-prepare": {**turn, **observed},
        "turn-commit": {**bodies["turn-commit"], "turn_id": ready["turn_id"]},
        "propose": {**bodies["propose"], "proposal_id": str(uuid4())},
    }


async def _body(caller: Caller, entry: OperationEntry) -> Body:
    bodies = await (_v1_bodies if entry in V1 else _memory_bodies)(caller)
    return bodies[entry.tool]


# The delivery loop writes these on its own, at any time.
_DELIVERED = ("attic_payloads", "attic_search", "evidence_outbox")


def _state(instance: Instance) -> dict[str, list[str]]:
    """Every row a request writes, but for the audit trail's, which a replay
    does add to."""
    names = [
        table
        for table in instance.tables()
        if not table.startswith("audit_") and table not in _DELIVERED
    ]
    # One transaction: each opens a session of its own.
    with instance.write() as con:
        return {
            table: sorted(
                repr(tuple(row)) for row in con.execute(f'SELECT * FROM "{table}"')
            )
            for table in names
        }


def _fail_after_mutation(
    monkeypatch: pytest.MonkeyPatch, *, commit: int = 1, rejected: bool = False
) -> None:
    """The request's ``commit``-th mutation commits, then fails unexpectedly."""
    real = CatalogueTransactions.mutate_idempotent
    seen = 0

    def mutate(self: Any, *args: Any, **kwargs: Any) -> MutationOutcome[Any]:
        nonlocal seen
        outcome = real(self, *args, **kwargs)
        assert isinstance(outcome, Rejected) is rejected, outcome
        seen += 1
        if seen == commit:
            raise RuntimeError(SECRET_TEXT)
        return outcome

    monkeypatch.setattr(CatalogueTransactions, "mutate_idempotent", mutate)


# ``turn-commit`` commits its claim on the key, then the custody, then the
# terminal record; every other operation commits once.
STEPS = [
    (entry, step)
    for entry in MUTATIONS
    for step in ((1, 2, 3) if entry.tool == "turn-commit" else (1,))
]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(("entry", "step"), STEPS, ids=_id)
async def test_a_failure_after_the_commit_is_answered_by_the_same_key(
    tmp_path: Path,
    transport: str,
    entry: OperationEntry,
    step: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        body = await _body(caller, entry)
        key = str(uuid4())
        before = _state(instance)
        with monkeypatch.context() as patch:
            _fail_after_mutation(patch, commit=step)
            _assert_internal(await caller.call(entry, body, key), "same-request")
        committed = _state(instance)
        assert committed != before

        repeat = await caller.call(entry, body, key)
        if entry.tool == "turn-commit" and step < 3:
            # The repeat finishes what the first call began.
            assert repeat["outcome"] == "committed", repeat
            committed = _state(instance)
            assert len(committed["facts"]) == len(before["facts"]) + 1
        else:
            assert repeat["outcome"] == "replayed", repeat
            assert _state(instance) == committed
        again = await caller.call(entry, body, key)
        assert again["outcome"] == "replayed"
        assert again["result"] == repeat["result"]
        # ``remember`` answers without its receipts unless asked for them.
        assert again.get("mutation_receipt") == repeat.get("mutation_receipt")
        assert _state(instance) == committed
        if entry.tool == "issue-credential":
            # The plaintext is never stored, so no repeat can return it.
            assert repeat["result"]["plaintext"] is None
            assert repeat["result"]["credential_id"]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    ("path", "renderers"),
    [
        (
            "/v1/ingest",
            [
                "cairn.transports.rest.v1.routes.success_envelope",
                "cairn.transports.mcp.server.success_envelope",
            ],
        ),
        ("/memory/v2/remember", ["cairn.transports.memory.dispatch.remember_envelope"]),
        ("/memory/v2/correct", ["cairn.transports.memory.dispatch.success_envelope"]),
    ],
)
async def test_an_answer_that_always_fails_says_the_same_each_time(
    tmp_path: Path,
    transport: str,
    path: str,
    renderers: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write is stored once however often the caller repeats it."""

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET_TEXT)

    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        entry = _entry(path)
        body = await _body(caller, entry)
        key = str(uuid4())
        with monkeypatch.context() as patch:
            for renderer in renderers:
                patch.setattr(renderer, fail)
            _assert_internal(await caller.call(entry, body, key), "same-request")
            committed = _state(instance)
            _assert_internal(await caller.call(entry, body, key), "same-request")
        assert (await caller.call(entry, body, key))["outcome"] == "replayed"
        assert _state(instance) == committed


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("entry", MUTATIONS, ids=_id)
async def test_a_failure_before_the_commit_stays_never(
    tmp_path: Path,
    transport: str,
    entry: OperationEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET_TEXT)

    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        body = await _body(caller, entry)
        key = str(uuid4())
        before = _state(instance)
        with monkeypatch.context() as patch:
            patch.setattr(CatalogueTransactions, "_record_mutation", fail)
            _assert_internal(await caller.call(entry, body, key), "never")
        assert _state(instance) == before
        assert (await caller.call(entry, body, key))["outcome"] == "committed"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("path", ["/v1/ingest", "/memory/v2/remember"])
@pytest.mark.parametrize("commit", ["denial", "conflict"])
async def test_a_failure_after_an_audit_only_commit_stays_never(
    tmp_path: Path,
    transport: str,
    path: str,
    commit: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        entry = _entry(path)
        body = await _body(caller, entry)
        key = str(uuid4())
        if commit == "conflict":
            assert (await caller.call(entry, body, key))["outcome"] == "committed"
            body = {**body, "facts": [{"body": "Another fact"}]}
        else:
            body = {**body, "scope": {**SCOPE, "realm": "unknown"}}
        before = _state(instance)
        ((events,),) = instance.rows("SELECT count(*) FROM audit_events")
        with monkeypatch.context() as patch:
            if commit == "conflict":
                _fail_after_mutation(patch, rejected=True)
            else:
                _fail_after_audit(patch)
            _assert_internal(await caller.call(entry, body, key), "never")
        # The refusal's event is committed, and nothing else.
        assert instance.rows("SELECT count(*) FROM audit_events") == [(events + 1,)]
        assert _state(instance) == before


def _fail_after_audit(
    monkeypatch: pytest.MonkeyPatch, before_failing: Callable[[], None] | None = None
) -> None:
    """A request's audit-only or compound commit succeeds, then fails. The
    delivery loop's own transactions, outside any request, are left alone."""

    def failing(real: Callable[..., Any]) -> Callable[..., Any]:
        def run(*args: Any, **kwargs: Any) -> Any:
            value = real(*args, **kwargs)
            if REQUEST_COMMIT.get() is not None:
                if before_failing is not None:
                    before_failing()
                raise RuntimeError(SECRET_TEXT)
            return value

        return run

    for name in ("append_audit", "execute_compound"):
        monkeypatch.setattr(
            CatalogueTransactions, name, failing(getattr(CatalogueTransactions, name))
        )


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("entry", READS, ids=_id)
async def test_an_operation_without_a_key_stays_never(
    tmp_path: Path,
    transport: str,
    entry: OperationEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        body = await _body(caller, entry)
        with monkeypatch.context() as patch:
            _fail_after_audit(patch)
            _assert_internal(await caller.call(entry, body, None), "never")


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_one_requests_commit_is_not_anothers(
    tmp_path: Path, transport: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read fails while a write of another request has committed and not
    yet answered: each has its own retry class."""
    committed, read_failed = threading.Event(), threading.Event()
    real = CatalogueTransactions.mutate_idempotent

    def mutate(self: Any, *args: Any, **kwargs: Any) -> Any:
        real(self, *args, **kwargs)
        committed.set()
        assert read_failed.wait(15)
        raise RuntimeError(SECRET_TEXT)

    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        remember, recall = _entry("/memory/v2/remember"), _entry("/memory/v2/recall")
        with monkeypatch.context() as patch:
            _fail_after_audit(patch)
            patch.setattr(CatalogueTransactions, "mutate_idempotent", mutate)
            write = asyncio.create_task(
                caller.call(
                    remember,
                    {
                        "scope": SCOPE,
                        "classification": "internal",
                        "facts": [{"body": "The port is 8123."}],
                    },
                    str(uuid4()),
                )
            )
            try:
                assert await asyncio.to_thread(committed.wait, 15)
                read = await caller.call(
                    recall, {"scope": SCOPE, "query": "port"}, None
                )
            finally:
                read_failed.set()
            _assert_internal(read, "never")
            _assert_internal(await write, "same-request")


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_lost_commit_proved_by_its_row_counts_as_committed(
    tmp_path: Path, transport: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    losses = 0

    def lose(connection: StoreWriteConnection) -> None:
        nonlocal losses
        connection.commit()
        losses += 1
        raise StoreCommitUnknown("acknowledgement_lost")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET_TEXT)

    # Read when the application composes its transactions.
    monkeypatch.setattr(transaction_layer, "_commit", lose)
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        monkeypatch.setattr("cairn.transports.memory.dispatch.remember_envelope", fail)
        body = {
            "scope": SCOPE,
            "classification": "internal",
            "facts": [{"body": "The port is 8123."}],
        }
        answer = await Caller(http, token, transport).call(
            _entry("/memory/v2/remember"), body, str(uuid4())
        )
        _assert_internal(answer, "same-request")
        assert losses >= 1


# The retry class while it is not known whether the write was committed.
UNKNOWN_OUTCOME_RETRY = "same-request"


class LostCommit:
    """The connection drops at one commit of a request, and the store cannot
    be asked whether it landed. Made before the application is composed, which
    is when the mutations' commit is read. The delivery loop's own commits,
    outside any request, are left alone."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, landed: bool) -> None:
        self._monkeypatch, self._landed = monkeypatch, landed
        self._left = 0
        monkeypatch.setattr(transaction_layer, "_commit", self._commit)

    def _commit(self, connection: StoreWriteConnection) -> None:
        if self._left and REQUEST_COMMIT.get() is not None:
            self._left -= 1
            if self._left == 0:
                if self._landed:
                    connection.commit()
                else:
                    connection.rollback()
                raise StoreCommitUnknown(SECRET_TEXT)
        connection.commit()

    @contextmanager
    def at(self, number: int) -> Iterator[None]:
        lose = self._commit
        append = CatalogueTransactions._append_in_transaction

        class Losing:
            """An audit-only append commits on the connection itself."""

            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def commit(self) -> None:
                lose(self._inner)

        def append_losing(
            transactions: Any, connection: Any, draft: Any, *, begin: bool
        ) -> Any:
            return append(transactions, Losing(connection), draft, begin=begin)

        def unreachable(store: PostgresStore) -> Any:
            raise StoreUnavailable(SECRET_TEXT)

        with self._monkeypatch.context() as patch:
            patch.setattr(PostgresStore, "resolve", unreachable)
            patch.setattr(
                CatalogueTransactions, "_append_in_transaction", append_losing
            )
            self._left = number
            yield
            assert self._left == 0, "the commit was not lost"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
@pytest.mark.parametrize(
    ("path", "step"),
    [
        ("/v1/ingest", 1),
        ("/v1/issue-credential", 1),
        ("/memory/v2/remember", 1),
        ("/memory/v2/correct", 1),
        # Its claim on the key, its custody and its terminal record.
        ("/memory/v2/turn-commit", 1),
        ("/memory/v2/turn-commit", 2),
        ("/memory/v2/turn-commit", 3),
    ],
)
async def test_a_commit_whose_outcome_is_unknown_can_be_repeated(
    tmp_path: Path,
    transport: str,
    landed: bool,
    path: str,
    step: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connection drops at the request's ``step``-th commit, and the store
    cannot be asked whether it landed. A repeat gives one write either way."""
    lose = LostCommit(monkeypatch, landed=landed)
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        entry = _entry(path)
        body = await _body(caller, entry)
        key = str(uuid4())
        before = _state(instance)
        with lose.at(step):
            _assert_internal(await caller.call(entry, body, key), UNKNOWN_OUTCOME_RETRY)
        lost = _state(instance)
        # The commits before the lost one are stored whatever became of it.
        assert (lost != before) is (landed or step > 1)

        repeat = await caller.call(entry, body, key)
        replayed = landed and (entry.tool != "turn-commit" or step == 3)
        assert repeat["outcome"] == ("replayed" if replayed else "committed"), repeat
        stored = _state(instance)
        assert (stored == lost) is replayed
        again = await caller.call(entry, body, key)
        assert again["outcome"] == "replayed"
        assert _state(instance) == stored
        new_facts = 0 if entry.tool in ("issue-credential", "correct") else 1
        assert len(stored["facts"]) == len(before["facts"]) + new_facts


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    ("path", "change"),
    [
        # Refused before the write's transaction, inside it, and by its key.
        ("/memory/v2/remember", {"scope": {**SCOPE, "realm": "unknown"}}),
        ("/v1/issue-credential", {"expires_at": "2020-01-01T00:00:00+00:00"}),
        ("/v1/ingest", {"facts": [{"body": "Another fact"}]}),
        # A read's own audit event.
        ("/memory/v2/recall", {}),
    ],
    ids=["denial", "rejection", "conflict", "read"],
)
async def test_an_audit_commit_whose_outcome_is_unknown_stays_never(
    tmp_path: Path,
    transport: str,
    path: str,
    change: Body,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lose = LostCommit(monkeypatch, landed=True)
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        caller = Caller(http, token, transport)
        entry = _entry(path)
        body = await _body(caller, entry)
        key = str(uuid4()) if entry.mutation else None
        if path == "/v1/ingest":
            assert (await caller.call(entry, body, key))["outcome"] == "committed"
        before = _state(instance)
        ((events,),) = instance.rows("SELECT count(*) FROM audit_events")
        with lose.at(1):
            _assert_internal(await caller.call(entry, {**body, **change}, key), "never")
        assert instance.rows("SELECT count(*) FROM audit_events") == [(events + 1,)]
        assert _state(instance) == before


def _at_commit(
    monkeypatch: pytest.MonkeyPatch, *, landed: bool, answer: str | Exception
) -> None:
    """The first COMMIT of a request takes effect or not. Then the server
    answers it with a real error of the SQLSTATE ``answer``, on a connection
    that stays open, or ``answer`` is raised."""
    real = postgres_store._send
    left = [answer]

    def send(pgconn: Any, text: bytes, *rest: Any) -> Any:
        if text != b"COMMIT" or not left or REQUEST_COMMIT.get() is None:
            return real(pgconn, text, *rest)
        real(pgconn, b"COMMIT" if landed else b"ROLLBACK", *rest)
        given = left.pop()
        if isinstance(given, Exception):
            raise given
        raising = (
            f"DO $$BEGIN RAISE SQLSTATE '{given}' USING MESSAGE='{SECRET_TEXT}'; END$$"
        )
        return real(pgconn, raising.encode(), *rest)

    monkeypatch.setattr(postgres_store, "_send", send)


async def _remember_twice(
    instance: Instance, caller: Caller, patch: pytest.MonkeyPatch
) -> tuple[Body, Body]:
    """The answer to a call at which ``patch`` strikes, and to its repeat,
    which leaves the fact stored once."""
    entry = _entry("/memory/v2/remember")
    body = {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": "The port is 8123."}],
    }
    key = str(uuid4())
    first = await caller.call(entry, body, key)
    patch.undo()
    repeat = await caller.call(entry, body, key)
    assert instance.rows("SELECT count(*) FROM facts") == [(1,)]
    return first, repeat


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
async def test_a_server_ending_at_the_commit_on_an_open_connection_is_resolved(
    tmp_path: Path, transport: str, landed: bool
) -> None:
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        with pytest.MonkeyPatch.context() as patch:
            _at_commit(patch, landed=landed, answer="57P01")
            first, repeat = await _remember_twice(
                instance, Caller(http, token, transport), patch
            )
    if landed:
        assert first["outcome"] == "committed", first
        assert repeat["outcome"] == "replayed"
    else:
        _assert_internal(first, "same-request")
        assert repeat["outcome"] == "committed"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
@pytest.mark.parametrize("where", ["commit", "resolve"])
async def test_an_unexpected_failure_of_the_commit_can_be_repeated(
    tmp_path: Path, transport: str, landed: bool, where: str
) -> None:
    def exhausted(store: PostgresStore) -> Any:
        raise MemoryError(SECRET_TEXT)

    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        with pytest.MonkeyPatch.context() as patch:
            if where == "commit":
                _at_commit(patch, landed=landed, answer=MemoryError(SECRET_TEXT))
            else:
                _at_commit(patch, landed=landed, answer=OSError(SECRET_TEXT))
                patch.setattr(PostgresStore, "resolve", exhausted)
            first, repeat = await _remember_twice(
                instance, Caller(http, token, transport), patch
            )
    _assert_internal(first, "same-request")
    assert repeat["outcome"] == ("replayed" if landed else "committed")


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("state", ["23503", "23Q01", "40001", "55P03"])
async def test_a_commit_the_server_refused_is_not_answered_as_a_write(
    tmp_path: Path, transport: str, state: str
) -> None:
    instance = Instance(tmp_path)
    token = _actor(instance)
    async with serve(instance) as http:
        with pytest.MonkeyPatch.context() as patch:
            _at_commit(patch, landed=False, answer=state)
            first, repeat = await _remember_twice(
                instance, Caller(http, token, transport), patch
            )
    if state == "55P03":
        assert first["failure"]["code"] == "dependency_unavailable"
        assert first["failure"]["retry"] == "after-delay"
    else:
        _assert_internal(first, "never")
    assert repeat["outcome"] == "committed"


def test_outside_a_request_nothing_is_marked() -> None:
    assert REQUEST_COMMIT.get() is None
    assert transaction_layer.internal_error_retry().value == "never"
