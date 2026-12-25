"""The custody checkpoint (``cairn.catalogue.custody_checkpoint``): what a
server's first start on an older catalogue binds, what stops it, and what
verification finds of a covered row afterwards."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import partial
from io import StringIO
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from asgi_lifespan import LifespanManager
from support import served
from support.catalogue_fixture import Catalogue
from support.stored_texts import DAMAGE, STORED_TEXTS
from support.tamper import connect as pg_connect
from test_custody_binding import (
    _ACTOR,
    _EVERY,
    _INGESTED,
    _NAME,
    _OTHERWISE,
    _PROMOTED,
    _authority,
    _change,
    _code,
    _event_draft,
    _events,
    _faults,
    _ingest,
    _kept,
    _raw,
    _texts,
    _verified,
)
from test_custody_binding import facts as facts
from test_verification import (
    _CUSTODY_AGENT_ID,
    INSTANCE_ID,
    NOW,
    bind_nothing,
    insert_grant,
    seed_realm,
)

from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.mutations import IngestAssertion, InvalidateFacts
from cairn.catalogue import (
    custody_binding,
    custody_checkpoint,
    transactions,
    verification,
)
from cairn.catalogue.audit import (
    AuditEvent,
    Classification,
    Scope,
    commits_custody,
)
from cairn.catalogue.custody_binding import (
    READ_ROWS,
    checkpoint_digest,
    covered_by_checkpoint,
    covered_rows,
)
from cairn.catalogue.store import StoreCommitUnknown, StoreError
from cairn.catalogue.transactions import CatalogueTransactions, Committed
from cairn.catalogue.verification import (
    CustodyCoverage,
    UnreadableTextError,
    VerificationError,
)
from cairn.runtime import cli, composition
from cairn.runtime.logging import configure_logging

pytestmark = pytest.mark.postgres
_ELSEWHERE, _EMPTY, _LATER = "elsewhere", "empty", "later"


def _realm(catalogue: Catalogue, realm: str) -> None:
    with catalogue.store(_NAME).write() as tx:
        seed_realm(tx, realm)
        insert_grant(
            tx,
            uuid4(),
            _CUSTODY_AGENT_ID,
            realm=realm,
            scope_segments="[]",
            operations='["ingest","invalidate","retrieve"]',
            read_clearance="restricted",
            write_classifications='["internal"]',
            created_at="2026-08-05T12:00:00.000000Z",
            expires_at="2027-08-05T12:00:00.000000Z",
        )
        tx.commit()


def _write(catalogue: Catalogue, realm: str, *bodies: str) -> tuple[str, ...]:
    """One ingest at the realm's root, and an invalidation of its first."""
    authority = _authority(catalogue)
    options: Any = {"correlation_id": uuid4()}
    ingested = authority.ingest(
        _ACTOR,
        IngestAssertion(
            Scope(realm, ()),
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            tuple(FactDraft(body, None, None) for body in bodies),
        ),
        idempotency_key=uuid4(),
        **options,
    )
    assert isinstance(ingested, Committed), ingested
    withdrawn = authority.invalidate(
        _ACTOR,
        InvalidateFacts(ingested.value.fact_ids[:1], "withdrawn", None),
        idempotency_key=uuid4(),
        **options,
    )
    assert isinstance(withdrawn, Committed), withdrawn
    return tuple(map(str, ingested.value.fact_ids))


@pytest.fixture
def older(
    catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> dict[str, str]:
    """A catalogue that every writer of a release before ``cairn.audit/v3``
    wrote, migrated and not started since, and the facts of ``STORED_TEXTS``
    in it."""
    bind_nothing(monkeypatch)
    facts: dict[str, str] = request.getfixturevalue("facts")
    monkeypatch.setattr(transactions, "commits_custody", commits_custody)
    assert all(event.draft.custody_digest is None for event in _events(catalogue))
    assert _kept(catalogue) == {}
    return facts


@pytest.fixture
def realms(
    catalogue: Catalogue, older: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    """``older`` with a second realm of older writes, one that has none, and
    one that this release wrote alone."""
    for realm in (_ELSEWHERE, _EMPTY, _LATER):
        _realm(catalogue, realm)
    bind_nothing(monkeypatch)
    _write(catalogue, _ELSEWHERE, "one", "two")
    monkeypatch.setattr(transactions, "commits_custody", commits_custody)
    _write(catalogue, _LATER, "of this release")
    return older


@pytest.fixture
def started(catalogue: Catalogue, older: dict[str, str]) -> dict[str, str]:
    _start(catalogue)
    return older


def _start(
    catalogue: Catalogue, name: str = _NAME, *, refused: str | None = None
) -> list[dict[str, Any]]:
    """A server's start and stop, and its checkpoint lines; or a start that is
    refused with the code ``refused``."""
    log = StringIO()
    logger = configure_logging(log)
    config = served.configured(catalogue, name, INSTANCE_ID)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(composition, "configure_logging", lambda stream: logger)
        application, _ = served.composed(
            catalogue, name, lambda: composition.build_application(config)
        )

    async def run() -> None:
        async with LifespanManager(application, startup_timeout=60):
            assert application.state.lifespan_started

    catalogue.hand_over(name)
    try:
        if refused is None:
            asyncio.run(run())
        else:
            with pytest.raises(VerificationError) as caught:
                asyncio.run(run())
            assert caught.value.code == refused
            assert application.state.start_refusal.code == refused
            assert not getattr(application.state, "lifespan_started", False)
    finally:
        catalogue.hand_over(name)
    lines = [json.loads(line) for line in log.getvalue().splitlines()]
    return [line for line in lines if line["event"] == "custody_checkpoint_written"]


def _checkpoints(catalogue: Catalogue) -> dict[str, AuditEvent]:
    found = [e for e in _events(catalogue) if e.draft.action_code == "bind-custody"]
    by_realm = {event.draft.chain_identity: event for event in found}
    assert len(by_realm) == len(found)
    return by_realm


def _state(catalogue: Catalogue) -> tuple[object, ...]:
    """All that a checkpoint's transaction writes to."""
    with _raw(catalogue) as connection:
        return tuple(
            connection.execute(f"SELECT * FROM {table} ORDER BY {key}").fetchall()
            for table, key in (
                ("audit_events", "event_id"),
                ("audit_heads", "chain_kind, chain_identity"),
                ("audit_scope_index", "chain_identity, sequence, role, ordinal"),
                ("text_hashes", "fact_id, text"),
            )
        )


# --- What it covers -----------------------------------------------------------


def _published_digest(
    connection: psycopg.Connection[Any], drafts: Iterable[Any]
) -> bytes:
    """The digest as the contract defines it, by none of Cairn's code."""
    named: dict[str, set[str]] = {
        "assertions": set(),
        "facts": set(),
        "fact_invalidations": set(),
    }
    mutations = set()
    for draft in drafts:
        named["assertions"].update(map(str, draft.affected_assertion_ids))
        withdraws = draft.action_code == "invalidate"
        named["fact_invalidations" if withdraws else "facts"].update(
            map(str, draft.affected_fact_ids)
        )
        mutations.add(str(draft.mutation_id))
    lines: list[dict[str, object]] = []
    for table, keys in named.items():
        key = "assertion_id" if table == "assertions" else "fact_id"
        rows = connection.execute(f"SELECT * FROM {table}")
        assert rows.description is not None
        columns = [column.name for column in rows.description]
        found = {
            row[columns.index(key)]: dict(zip(columns, row, strict=True))
            for row in rows.fetchall()
        }
        for identity in sorted(keys):
            line = found[identity]
            for text in ("body", "reason"):
                if text in line:
                    line[f"{text}_sha256"] = hashlib.sha256(line.pop(text)).hexdigest()
            lines.append(line)
    results = connection.execute(
        "SELECT mutation_id, operation, result_schema, result_bytes "
        "FROM idempotency_records"
    ).fetchall()
    lines += [
        {
            "mutation_id": mutation,
            "operation": operation,
            "result_schema": schema,
            "result_sha256": hashlib.sha256(stored).hexdigest(),
        }
        for mutation, operation, schema, stored in sorted(results)
        if mutation in mutations
    ]
    return hashlib.sha256(
        b"cairn.custody/v1\x00"
        + b"".join(
            json.dumps(
                line, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
            + b"\n"
            for line in lines
        )
    ).digest()


def test_the_first_start_binds_every_older_write_of_each_realm_and_no_later_one_does(
    catalogue: Catalogue, realms: dict[str, str]
) -> None:
    before = _events(catalogue)
    older_drafts = {
        realm: [
            event.draft
            for event in before
            if event.draft.chain_identity == realm
            and commits_custody(event.draft)
            and event.draft.custody_digest is None
        ]
        for realm in ("local", _ELSEWHERE)
    }
    unbound = sum(map(len, older_drafts.values()))
    assert len(older_drafts[_ELSEWHERE]) == 2 and unbound > 10
    verified = _verified(catalogue)
    assert verified.unbound_write_count == unbound

    lines = _start(catalogue)

    events = _events(catalogue)
    assert [event for event in events if event in before] == before
    checkpoints = _checkpoints(catalogue)
    assert checkpoints.keys() == older_drafts.keys()
    assert len(events) == len(before) + 2
    with _raw(catalogue) as connection:
        for realm, event in checkpoints.items():
            expected = _published_digest(connection, older_drafts[realm])
            assert event.draft.custody_digest == expected
            assert event.draft.schema == "cairn.audit/v3"
            assert event.draft.target_scope == Scope(realm, ())
            assert event.draft.reason_code == "custody_bound"
            assert event.draft.principal_id is None
    assert _kept(catalogue) == _texts(catalogue)
    after = _verified(catalogue)
    assert after.unbound_write_count == 0
    assert after.event_count == verified.event_count + 2

    assert [line["realm"] for line in lines] == [_ELSEWHERE, "local"]
    for line in lines:
        assert line.keys() == {
            "covered_rows",
            "covered_writes",
            "duration_ms",
            "event",
            "instance_id",
            "realm",
            "time",
        }
        assert line["covered_writes"] == len(older_drafts[line["realm"]])
        rows = {
            row for draft in older_drafts[line["realm"]] for row in covered_rows(draft)
        }
        assert line["covered_rows"] == len(rows)
        assert line["duration_ms"] > 0

    state = _state(catalogue)
    assert _start(catalogue) == []
    assert _state(catalogue) == state


def test_an_empty_catalogue_and_one_of_this_release_get_no_checkpoint(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    """The realm of the fixture was written by this release from the start."""
    _realm(catalogue, _EMPTY)
    state = _state(catalogue)
    assert _start(catalogue) == []
    assert _state(catalogue) == state
    catalogue.create("nothing", INSTANCE_ID, NOW)
    assert _start(catalogue, "nothing") == []
    report = catalogue.verify("nothing", INSTANCE_ID)
    assert (report.event_count, report.unbound_write_count) == (0, 0)


def _counted(reading: Any, sizes: list[int], sql: str, parameters: Any = ()) -> Any:
    sizes.append(len(parameters))
    return reading.execute(sql, parameters)


def test_a_paged_digest_is_the_digest_whatever_the_page(
    catalogue: Catalogue, older: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    drafts = [e.draft for e in _events(catalogue) if commits_custody(e.draft)]
    covered = covered_by_checkpoint(drafts)
    with _raw(catalogue) as connection:
        expected = _published_digest(connection, drafts)
    sizes: list[int] = []
    for size in (1, 7, READ_ROWS):
        monkeypatch.setattr(custody_binding, "READ_ROWS", size)
        with catalogue.store(_NAME).read() as reading:
            counted: Any = SimpleNamespace(execute=partial(_counted, reading, sizes))
            results = partial(custody_binding.read_results, counted)
            assert checkpoint_digest(counted, covered, results) == expected
        assert max(sizes) <= size
        assert len(covered.rows) > 7
        sizes.clear()


def test_a_digest_written_before_the_checkpoint_leaves_the_older_writes_to_it(
    catalogue: Catalogue, older: dict[str, str]
) -> None:
    """The order a command that wrote custody without a start would give."""
    count = _verified(catalogue).unbound_write_count
    written = _ingest(_authority(catalogue), "before the first start")
    assert isinstance(written, Committed)
    assert _verified(catalogue).unbound_write_count == count > 0
    (line,) = _start(catalogue)
    assert line["covered_writes"] == count
    assert _verified(catalogue).unbound_write_count == 0
    assert isinstance(_ingest(_authority(catalogue), "and after"), Committed)
    assert _start(catalogue) == []
    _verified(catalogue)
    for fact in (older["ingested"], str(written.value.fact_ids[0])):
        change = "UPDATE facts SET trust = ? WHERE fact_id = ?"
        _change(catalogue, change, "validated", fact)
        assert _code(catalogue, "skip") == "custody_binding_mismatch"
        _change(catalogue, change, "candidate", fact)
    _verified(catalogue)


def test_the_commands_that_own_an_older_catalogue_write_no_custody_event(
    catalogue: Catalogue, older: dict[str, str]
) -> None:
    """Of them, only a server's start writes a checkpoint."""
    count = _verified(catalogue).unbound_write_count
    options: dict[str, Any] = {
        "clock": lambda: NOW,
        "uuid_factory": uuid4,
        "entropy": lambda size: bytes(size),
    }
    served.bootstrap(
        catalogue, _NAME, INSTANCE_ID, realm_id="another", label="admin", **options
    )
    served.recover(
        catalogue,
        _NAME,
        INSTANCE_ID,
        realm_id="local",
        principal_id=None,
        label="recovered",
        **options,
    )
    catalogue.rebuild_scope_index(_NAME, INSTANCE_ID)
    assert _verified(catalogue).unbound_write_count == count
    assert all(event.draft.custody_digest is None for event in _events(catalogue))
    assert [line["realm"] for line in _start(catalogue)] == ["local"]
    catalogue.rebuild_scope_index(_NAME, INSTANCE_ID)
    assert _verified(catalogue).unbound_write_count == 0


@pytest.mark.parametrize("accept", [False, True])
def test_verify_counts_the_unbound_writes_until_the_first_start(
    catalogue: Catalogue,
    older: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    accept: bool,
) -> None:
    writes = sum(commits_custody(event.draft) for event in _events(catalogue))
    for expected in (writes, 0):
        assert (
            served.owning(
                catalogue,
                _NAME,
                INSTANCE_ID,
                lambda config: cli._run_verify(config, accept=accept),
            )
            == 0
        )
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "ok"
        assert payload["unbound_write_count"] == expected
        _start(catalogue)
        capsys.readouterr()


# --- What stops it ------------------------------------------------------------


def _before_the_commit(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[Any], None], realm: str = "local"
) -> None:
    """``act`` on the checkpoint's connection once ``realm``'s has verified."""
    real = verification.verify_written_checkpoint

    def verified(connection: Any, custody: Any, checked: str) -> None:
        real(connection, custody, checked)
        if checked == realm:
            act(connection)

    monkeypatch.setattr(custody_checkpoint, "verify_written_checkpoint", verified)


@pytest.mark.parametrize("at", ["first-read", "commit"])
def test_a_crash_before_the_commit_leaves_the_catalogue_as_it_was(
    catalogue: Catalogue,
    realms: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    at: str,
) -> None:
    """The server ends the session: what a process that dies there leaves. A
    row that the lost connection did not read is no finding."""
    before = _state(catalogue)
    ended: list[bool] = []

    def end(connection: Any) -> None:
        with pg_connect(catalogue.database(_NAME).conninfo(), autocommit=True) as admin:
            rows = admin.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE state = 'idle in transaction' AND backend_xid IS NOT NULL "
                "AND datname = current_database()"
            ).fetchall()
            ended.extend(row[0] for row in rows)

    def read(connection: Any, *arguments: Any) -> None:
        end(connection)
        verification.verify_written_checkpoint(connection, *arguments)

    with monkeypatch.context() as patched:
        if at == "commit":
            _before_the_commit(patched, end)
        else:
            patched.setattr(custody_checkpoint, "verify_written_checkpoint", read)
        _start(catalogue, refused="catalogue_unavailable")
    assert ended == [True]
    assert _state(catalogue) == before
    assert len(_start(catalogue)) == 2
    assert _verified(catalogue).unbound_write_count == 0


@pytest.mark.parametrize("outcome", ["refused", "lost", "lost-after-it-took-effect"])
def test_a_commit_that_fails_is_settled_by_the_next_start(
    catalogue: Catalogue,
    realms: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    before = _state(catalogue)

    def commit(connection: Any) -> None:
        if outcome == "refused":
            raise StoreError("53100 store_statement_failed")
        if outcome == "lost-after-it-took-effect":
            connection.commit()
        raise StoreCommitUnknown("store_commit_unknown")

    with monkeypatch.context() as patched:
        patched.setattr(transactions, "_commit", commit)
        _start(catalogue, refused="catalogue_unavailable")
    committed = outcome == "lost-after-it-took-effect"
    assert (_state(catalogue) == before) is not committed
    assert len(_start(catalogue)) == (0 if committed else 2)
    assert len(_checkpoints(catalogue)) == 2
    assert _verified(catalogue).unbound_write_count == 0


@pytest.mark.parametrize("asked", ["before-the-commit", "as-it-commits"])
@pytest.mark.parametrize("by", ["cancellation", "signal"])
def test_a_start_that_is_told_to_stop_writes_no_checkpoint_or_logs_it(
    catalogue: Catalogue,
    realms: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    asked: str,
    by: str,
) -> None:
    """The worker is in the checkpoint's transaction when exit is asked for."""
    before = _state(catalogue)
    log = StringIO()
    logger = configure_logging(log)
    config = served.configured(catalogue, _NAME, INSTANCE_ID)
    reached, stopped = threading.Event(), threading.Event()

    def pause(connection: Any) -> None:
        reached.set()
        assert stopped.wait(30)

    if asked == "before-the-commit":
        _before_the_commit(monkeypatch, pause)
    else:
        real = transactions._commit

        def commit(connection: Any) -> None:
            pause(connection)
            real(connection)

        monkeypatch.setattr(transactions, "_commit", commit)
    monkeypatch.setattr(composition, "configure_logging", lambda stream: logger)
    application, _ = served.composed(
        catalogue, _NAME, lambda: composition.build_application(config)
    )
    begin_shutdown = application.state.begin_shutdown

    async def run() -> None:
        async def start() -> None:
            async with application.router.lifespan_context(application):
                pass

        task = asyncio.create_task(start())
        assert await asyncio.to_thread(reached.wait, 30)
        if by == "cancellation":
            task.cancel()
            await asyncio.sleep(0.2)  # its handler asks for the exit
        else:
            begin_shutdown()
        assert not task.done()
        stopped.set()
        if by == "cancellation":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif asked == "before-the-commit":
            with pytest.raises(VerificationError, match="catalogue_unavailable"):
                await task
        else:
            await task

    catalogue.hand_over(_NAME)
    try:
        asyncio.run(run())
    finally:
        catalogue.hand_over(_NAME)
        monkeypatch.undo()
    logged = log.getvalue().count('"custody_checkpoint_written"')
    if asked == "before-the-commit":
        assert (_state(catalogue) == before, logged) == (True, 0)
        assert len(_start(catalogue)) == 2
    else:
        assert (len(_checkpoints(catalogue)), logged) == (2, 2)
        assert _start(catalogue) == []


def test_a_checkpoint_that_does_not_verify_commits_nothing_in_any_realm(
    catalogue: Catalogue, realms: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _state(catalogue)
    real = custody_checkpoint.write_custody_checkpoints

    def wrong_for_the_second(writer: Any, custody: Any, **options: Any) -> Any:
        assert custody.digests.keys() == {_ELSEWHERE, "local"}
        digests = custody.digests | {"local": bytes(32)}
        return real(writer, replace(custody, digests=digests), **options)

    with monkeypatch.context() as patched:
        patched.setattr(composition, "write_custody_checkpoints", wrong_for_the_second)
        _start(catalogue, refused="custody_checkpoint_failed")
    assert _state(catalogue) == before
    assert _verified(catalogue).unbound_write_count > 0
    assert len(_start(catalogue)) == 2


@pytest.mark.parametrize("change", ["event", "result", "row"])
def test_a_change_between_the_verification_and_the_checkpoint_refuses_it(
    catalogue: Catalogue,
    older: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """By a session outside Cairn: one that writes through a store is fenced.
    The changed row is one that the verification would have refused: bound, it
    would refuse every later start, and so would its repair."""
    recorded = "UPDATE facts SET recorded_at = ? WHERE fact_id = ?"
    with _raw(catalogue) as connection:
        ((was,),) = connection.execute(
            "SELECT recorded_at FROM facts WHERE fact_id = %s", (older["withdrawn"],)
        ).fetchall()
    real = custody_checkpoint.write_custody_checkpoints

    def changed(*arguments: Any, **options: Any) -> Any:
        if change == "event":
            catalogue_writer = CatalogueTransactions(
                arguments[0].store,
                writer_gate=threading.Lock(),
                clock=lambda: NOW,
                uuid_factory=uuid4,
            )
            draft = replace(
                _event_draft("ingest", ()), mutation_id=None, idempotency_key=None
            )
            catalogue_writer.append_audit(draft)
        elif change == "row":
            _change(
                catalogue, recorded, "2099-01-01T00:00:00.000000Z", older["withdrawn"]
            )
        else:
            _change(
                catalogue,
                "UPDATE idempotency_records SET result_schema = ? "
                "WHERE operation = 'promote'",
                "cairn.another/v1",
            )
        return real(*arguments, **options)

    with monkeypatch.context() as patched:
        patched.setattr(composition, "write_custody_checkpoints", changed)
        _start(catalogue, refused="custody_checkpoint_failed")
    assert _checkpoints(catalogue) == {}
    assert _kept(catalogue) == {}
    # The next start judges what is there now.
    if change == "row":
        _start(catalogue, refused="custody_temporal_invalid")
        _change(catalogue, recorded, was, older["withdrawn"])
    assert len(_start(catalogue)) == 1


def test_nothing_else_writes_or_waits_to_read_while_it_is_written(
    catalogue: Catalogue, older: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its transaction holds the row every writer, new owner and migration
    locks first. A plain read, a backup's among them, does not wait."""
    found: list[object] = []

    def probe(connection: Any) -> None:
        with pg_connect(catalogue.database(_NAME).conninfo()) as other:
            other.execute("SET lock_timeout = '200ms'")
            found.append(
                other.execute(
                    "SELECT count(*) FROM cairn.audit_events "
                    "WHERE action_code = 'bind-custody'"
                ).fetchall()
            )
            try:
                other.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
            except psycopg.errors.LockNotAvailable:
                found.append("locked")

    _before_the_commit(monkeypatch, probe)
    assert len(_start(catalogue)) == 1
    assert found == [[(0,)], "locked"]


def test_a_catalogue_that_does_not_verify_gets_no_checkpoint(
    catalogue: Catalogue, older: dict[str, str]
) -> None:
    before = _state(catalogue)
    change = "UPDATE facts SET recorded_at = ? WHERE fact_id = ?"
    with _raw(catalogue) as connection:
        ((was,),) = connection.execute(
            "SELECT recorded_at FROM facts WHERE fact_id = %s", (older["withdrawn"],)
        ).fetchall()
    _change(catalogue, change, "2099-01-01T00:00:00.000000Z", older["withdrawn"])
    _start(catalogue, refused="custody_temporal_invalid")
    assert _state(catalogue) == before
    _change(catalogue, change, was, older["withdrawn"])
    assert len(_start(catalogue)) == 1


def test_a_text_postgresql_cannot_read_stops_the_start_and_no_realm_is_bound(
    catalogue: Catalogue, realms: dict[str, str]
) -> None:
    """Its stored part is lost. The realm bound first has no such text."""
    fact = realms["withdrawn"]
    with _raw(catalogue) as connection:
        connection.execute("ALTER TABLE facts ALTER body SET STORAGE EXTERNAL")
        connection.execute(
            "UPDATE facts SET body = convert_to(repeat('x', 9000), 'UTF8') "
            "WHERE fact_id = %s",
            (fact,),
        )
        connection.execute("ALTER TABLE facts ALTER body SET STORAGE EXTENDED")
        ((oid, toast),) = connection.execute(
            "SELECT reltoastrelid, reltoastrelid::regclass::text FROM pg_class "
            "WHERE oid = 'facts'::regclass"
        ).fetchall()
        # The server changes no TOAST table: for a moment it is a plain one. A
        # deleted part could still be read until it was vacuumed away.
        connection.execute("SET allow_system_table_mods = on")
        for kind in ("r", "t"):
            connection.execute(
                "UPDATE pg_class SET relkind = %s WHERE oid = %s", (kind, oid)
            )
            if kind == "r":
                connection.execute(f"TRUNCATE {toast}")
    with _raw(catalogue) as connection:
        with pytest.raises(psycopg.Error, match="missing chunk"):
            connection.execute("SELECT sha256(body) FROM facts").fetchall()
    before = _state(catalogue)
    _start(catalogue, refused="custody_value_invalid")
    assert _state(catalogue) == before


# --- What verification finds afterwards ---------------------------------------

_RESULT_OF = (
    "mutation_id = (SELECT mutation_id FROM idempotency_records "
    "WHERE operation = 'ingest' "
    "AND position(convert_to(?, 'UTF8') IN result_bytes) > 0)"
)
# A change to each kind of covered row and to each column of a stored result
# that no other check finds, and the text of ``STORED_TEXTS`` it is made for.
_CHANGES = {
    "fact": ("UPDATE facts SET trust = 'validated' WHERE fact_id = ?", "ingested"),
    "body": ("UPDATE facts SET body = 'edited' WHERE fact_id = ?", "ingested"),
    "promoted-fact": (
        "UPDATE facts SET valid_to = '2099-01-01T00:00:00.000000Z' WHERE fact_id = ?",
        "promoted",
    ),
    "assertion": (
        "UPDATE assertions SET source_type = 'human' WHERE assertion_id = "
        "(SELECT assertion_id FROM facts WHERE fact_id = ?)",
        "ingested",
    ),
    "reason": (
        "UPDATE fact_invalidations SET reason = 'edited' WHERE fact_id = ?",
        "withdrawn",
    ),
    "invalidation-gone": (
        "DELETE FROM fact_invalidations WHERE fact_id = ?",
        "withdrawn",
    ),
    "result-operation": (
        f"UPDATE idempotency_records SET operation = 'another' WHERE {_RESULT_OF}",
        "ingested",
    ),
    "result-schema": (
        "UPDATE idempotency_records SET result_schema = 'cairn.another/v1' "
        f"WHERE {_RESULT_OF}",
        "ingested",
    ),
    "result-bytes": (
        "WITH changed AS (SELECT mutation_id, convert_to(replace(convert_from("
        "result_bytes, 'UTF8'), '{\"mutation', '{\"added\":1,\"mutation'), 'UTF8') "
        f"AS bytes FROM idempotency_records WHERE {_RESULT_OF}) "
        "UPDATE idempotency_records r SET result_bytes = bytes, "
        "result_digest = sha256(bytes) FROM changed c "
        "WHERE c.mutation_id = r.mutation_id",
        "ingested",
    ),
}


@pytest.mark.parametrize("damaged", [False, True], ids=["alone", "beside-damage"])
@pytest.mark.parametrize("change", _CHANGES)
def test_a_change_of_a_covered_row_or_result_is_refused_everywhere(
    catalogue: Catalogue, started: dict[str, str], change: str, damaged: bool
) -> None:
    if damaged:
        # The replacement's own write, and both reasons of another.
        for name in ("replacement", "superseded"):
            text = STORED_TEXTS[name]
            _change(catalogue, DAMAGE[text], b"\xff", started[name])
        _verified(catalogue, "skip")
        report = _verified(catalogue, "report").unreadable_texts
        assert report is not None and report.facts == 2
    statement, name = _CHANGES[change]
    _change(catalogue, statement, started[name])
    checkpoint = _checkpoints(catalogue)["local"]
    # A start, and ``cairn verify`` without its option and with it.
    for stored_text in _EVERY:
        with pytest.raises(VerificationError) as caught:
            _verified(catalogue, stored_text)
        assert caught.value.code == "custody_binding_mismatch"
        assert caught.value.event == checkpoint
    _start(catalogue, refused="custody_binding_mismatch")


def _checkpoint_code(catalogue: Catalogue, events: list[AuditEvent]) -> str | None:
    """What the checkpoint alone says, whatever a more particular check says."""
    coverage = CustodyCoverage()
    for event in events:
        coverage.add(event)
    ((event, covered),) = coverage.checkpoints
    with catalogue.store(_NAME).read() as reading:
        try:
            verification._verify_checkpoint(
                reading,
                event,
                covered,
                partial(custody_binding.read_results, reading),
                None,
            )
        except VerificationError as error:
            return error.code
    return None


@pytest.mark.parametrize("damaged", [False, True], ids=["alone", "beside-damage"])
def test_a_change_of_any_covered_column_of_any_row_differs_from_the_checkpoint(
    catalogue: Catalogue, started: dict[str, str], damaged: bool
) -> None:
    if damaged:
        for name in ("ingested", "session", "superseded"):
            _change(catalogue, DAMAGE[STORED_TEXTS[name]], b"\xff", started[name])
    events = _events(catalogue)
    assert _checkpoint_code(catalogue, events) is None
    tables: dict[str, tuple[str, dict[str, object]]] = {
        "assertions": ("assertion_id", _OTHERWISE["assertions"]),
        "facts": ("fact_id", _OTHERWISE["facts"]),
        "fact_invalidations": ("fact_id", _OTHERWISE["fact_invalidations"]),
        "idempotency_records": (
            "mutation_id",
            {
                "operation": "another",
                "result_schema": "cairn.another/v1",
                "result_bytes": b"{}",
                "mutation_id": "99999999-9999-4999-8999-999999999999",
            },
        ),
    }
    covered = {
        *(row for e in events for row in covered_rows(e.draft)),
        *(
            ("idempotency_records", str(e.draft.mutation_id))
            for e in events
            if commits_custody(e.draft)
        ),
    }
    tried: set[tuple[str, str]] = set()
    with _raw(catalogue) as connection:
        for table, (key, values) in tables.items():
            names = [key, *(column for column in values if column != key)]
            rows = connection.execute(
                f"SELECT {', '.join(names)} FROM {table}"
            ).fetchall()
            for row in rows:
                before = dict(zip(names, row, strict=True))
                if (table, before[key]) not in covered:
                    continue
                for column, value in values.items():
                    if before[column] is None and column in _INGESTED | _PROMOTED:
                        continue
                    change = f"UPDATE {table} SET {column} = %s WHERE {key} = %s"
                    connection.execute(change, (value, before[key]))
                    connection.commit()
                    found = _checkpoint_code(catalogue, events)
                    assert found == "custody_binding_mismatch", (table, column)
                    now = value if column == key else before[key]
                    connection.execute(change, (before[column], now))
                    connection.commit()
                    tried.add((table, column))
    assert tried == {
        (table, column) for table, (_, values) in tables.items() for column in values
    }
    assert _checkpoint_code(catalogue, events) is None


@pytest.mark.parametrize("name", STORED_TEXTS)
def test_a_covered_text_damaged_later_is_excused_by_its_kept_hash_alone(
    catalogue: Catalogue, started: dict[str, str], name: str
) -> None:
    text = STORED_TEXTS[name]
    _change(catalogue, DAMAGE[text], b"\xff", started[name])
    assert _start(catalogue) == []
    with pytest.raises(UnreadableTextError):
        _verified(catalogue)
    accepted = _verified(catalogue, "report").unreadable_texts
    assert accepted is not None and accepted.fact_ids == (started[name],)
    _change(
        catalogue,
        "DELETE FROM text_hashes WHERE fact_id = ? AND text = ?",
        started[name],
        text,
    )
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_binding_mismatch"


def test_the_hashes_a_checkpoint_proves_are_owed(
    catalogue: Catalogue, started: dict[str, str]
) -> None:
    gone, wrong = started["promoted"], started["withdrawn"]
    _change(catalogue, "DELETE FROM text_hashes WHERE fact_id = ?", gone)
    _change(
        catalogue,
        "UPDATE text_hashes SET sha256 = sha256('other') "
        "WHERE fact_id = ? AND text = 'reason'",
        wrong,
    )
    assert _faults(catalogue) == {(gone, "body", "missing"), (wrong, "reason", "wrong")}


def test_a_text_damaged_before_it_is_bound_as_it_is(
    catalogue: Catalogue, older: dict[str, str]
) -> None:
    """The start passes, now and later, ``cairn verify`` goes on reporting the
    text, and its original bytes are now a change."""
    fact, reason = older["ingested"], older["withdrawn"]
    with _raw(catalogue) as connection:
        ((body,),) = connection.execute(
            "SELECT body FROM facts WHERE fact_id = %s", (fact,)
        ).fetchall()
    _change(catalogue, DAMAGE["body"], b"\xff", fact)
    _change(catalogue, DAMAGE["reason"], b"\xfe", reason)
    assert len(_start(catalogue)) == 1
    assert _start(catalogue) == []
    assert _kept(catalogue)[fact, "body"] == hashlib.sha256(b"\xff").digest()
    assert _kept(catalogue) == _texts(catalogue)
    with pytest.raises(UnreadableTextError):
        _verified(catalogue)
    accepted = _verified(catalogue, "report").unreadable_texts
    assert accepted is not None and accepted.facts == 2
    _change(catalogue, DAMAGE["body"], body, fact)
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_binding_mismatch"


def test_a_hash_that_was_there_first_stops_no_checkpoint(
    catalogue: Catalogue, older: dict[str, str]
) -> None:
    fact = older["ingested"]
    _change(
        catalogue, "INSERT INTO text_hashes VALUES (?, 'body', sha256('other'))", fact
    )
    assert _faults(catalogue) == {(fact, "body", "uncovered")}
    assert len(_start(catalogue)) == 1
    assert _faults(catalogue) == {(fact, "body", "wrong")}
    assert _start(catalogue) == []


def test_a_row_that_was_gone_before_it_is_refused_with_and_without_it(
    catalogue: Catalogue, older: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier release did not miss the row, and bound it as gone. Its
    return is then a change like any other."""
    fact = str(_ingest_older(catalogue))
    with _raw(catalogue) as connection:
        # As once the fact has been delivered.
        connection.execute("DELETE FROM projection_outbox")
        (row,) = connection.execute(
            "DELETE FROM facts WHERE fact_id = %s RETURNING *", (fact,)
        ).fetchall()
    assert _code(catalogue, "skip") == "custody_reference_invalid"
    with monkeypatch.context() as earlier:
        earlier.setattr(verification, "_custody_kept", lambda *_: True)
        assert len(_start(catalogue)) == 1
    assert _code(catalogue, "skip") == "custody_reference_invalid"
    marks = ", ".join("?" for _ in row)
    _change(catalogue, f"INSERT INTO facts VALUES ({marks})", *row)
    assert _code(catalogue, "skip") == "custody_binding_mismatch"


def _ingest_older(catalogue: Catalogue) -> UUID:
    with pytest.MonkeyPatch.context() as patched:
        bind_nothing(patched)
        written = _ingest(_authority(catalogue), "to be lost", "its neighbour")
    assert isinstance(written, Committed)
    fact: UUID = written.value.fact_ids[0]
    return fact


# --- The rules of the chain ---------------------------------------------------


def test_a_second_checkpoint_and_one_that_covers_nothing_are_refused(
    catalogue: Catalogue, started: dict[str, str]
) -> None:
    _realm(catalogue, _EMPTY)
    # The realm of older writes has one; the other has nothing to cover.
    for realm in ("local", _EMPTY):
        name = f"{_NAME}-{realm}"
        catalogue.copy(_NAME, name)
        writer = CatalogueTransactions(
            catalogue.store(name),
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=uuid4,
        )
        receipt = writer.append_audit(
            custody_checkpoint._draft(realm, bytes(32), uuid4())
        )
        for stored_text in _EVERY:
            with pytest.raises(VerificationError) as caught:
                verification.verify_store(
                    catalogue.store(name), INSTANCE_ID, stored_text=stored_text
                )
            assert caught.value.code == "custody_checkpoint_invalid"
            assert caught.value.event is not None
            assert caught.value.event.event_id == receipt.event_id


@pytest.mark.parametrize("field", ["reason_code", "principal_id"])
def test_a_checkpoint_that_is_not_as_cairn_writes_it_is_refused(
    catalogue: Catalogue,
    older: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    """Its digest is right."""
    value: Any = "maintenance" if field == "reason_code" else _CUSTODY_AGENT_ID
    draft = custody_checkpoint._draft
    monkeypatch.setattr(
        custody_checkpoint,
        "_draft",
        lambda *arguments: replace(draft(*arguments), **{field: value}),
    )
    monkeypatch.setattr(
        custody_checkpoint, "verify_written_checkpoint", lambda *arguments: None
    )
    _start(catalogue)
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_checkpoint_invalid"


def test_a_write_without_a_digest_after_the_checkpoint_is_refused(
    catalogue: Catalogue, started: dict[str, str]
) -> None:
    _ingest_older(catalogue)
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_binding_missing"
    _start(catalogue, refused="custody_binding_missing")
