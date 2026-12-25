"""The ownership lease of a PostgreSQL catalogue (plan slice 4, PR A)."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from types import FrameType
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from support.postgres import EmptyDatabase, PostgresDatabase
from support.served import lease_free
from support.tamper import connect as pg_connect

from cairn.catalogue import pg_lease
from cairn.catalogue.pg_lease import (
    OWN_STATEMENTS,
    Ownership,
    PostgresLease,
    fence_statements,
    owned,
)
from cairn.catalogue.pg_migration import LEASE_KEY, Secret, initialise_instance
from cairn.runtime.lease import LeaseError

pytestmark = pytest.mark.postgres

INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)

Make = Callable[..., PostgresLease]


@pytest.fixture
def database(postgres_database: PostgresDatabase) -> PostgresDatabase:
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    return postgres_database


@pytest.fixture
def make(database: PostgresDatabase) -> Iterator[Make]:
    leases: list[PostgresLease] = []

    def build(**options: Any) -> PostgresLease:
        options.setdefault("run_id", uuid4())
        lease = PostgresLease(database.app.login(), **options)
        leases.append(lease)
        return lease

    try:
        yield build
    finally:
        for lease in leases:
            lease.release()


@pytest.fixture
def admin(database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with pg_connect(database.conninfo(), autocommit=True) as connection:
        yield connection


def _gate(admin: psycopg.Connection[Any]) -> tuple[int, str | None]:
    row = admin.execute("SELECT epoch, run_id FROM cairn.instance_gate").fetchone()
    assert row is not None
    return row[0], row[1]


def _pid(lease: PostgresLease) -> int:
    holder = lease._holder
    assert holder is not None
    return holder[0]


def _terminate(admin: psycopg.Connection[Any], pid: int) -> None:
    admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
    _wait_until_gone(admin, pid)


def _wait_until_gone(admin: psycopg.Connection[Any], pid: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not admin.execute(
            "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone():
            return
        time.sleep(0.01)
    raise AssertionError("the backend did not end")


def _wait_until_blocked(admin: psycopg.Connection[Any], count: int = 1) -> None:
    """Until ``count`` backends of this database wait for a lock: a thread
    that has been started is then known to have sent its statement and to
    be queued, which a sleep does not establish."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = "
            "current_database() AND wait_event_type = 'Lock'"
        ).fetchone()
        assert row is not None
        if row[0] >= count:
            return
        time.sleep(0.01)
    raise AssertionError("no backend came to wait for a lock")


def _code(action: Callable[[], object]) -> str:
    with pytest.raises(LeaseError) as caught:
        action()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    return caught.value.code


# --- Taking and giving up ---------------------------------------------------------


def test_one_lease_at_a_time(make: Make, database: PostgresDatabase) -> None:
    first, second, third = make(), make(), make()
    first.acquire()
    first.acquire()  # idempotent while held
    assert _code(second.acquire) == "already_locked"
    # A refused lease is dead; it does not retry.
    assert _code(second.acquire) == "data_unavailable"
    first.release()
    lease_free(database)
    third.acquire()


def test_the_lease_is_per_database(make: Make, database: PostgresDatabase) -> None:
    """Advisory locks belong to a database: a lease held on another does
    not refuse this one."""
    with pg_connect(database.conninfo("postgres"), autocommit=True) as other:
        other.execute("BEGIN")
        assert other.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", LEASE_KEY
        ).fetchone() == (True,)
        make().acquire()


def test_a_lease_survives_the_roles_timeouts(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """A role default of either timeout that ends an idle transaction does
    not end the lease: the session switches both off."""
    for setting in ("idle_in_transaction_session_timeout", "transaction_timeout"):
        admin.execute(
            sql.SQL("ALTER ROLE cairn_app IN DATABASE {} SET {} = '200ms'").format(
                sql.Identifier(database.dbname), sql.Identifier(setting)
            )
        )
    # The defaults do end a transaction that leaves them alone.
    plain = pg_connect(database.app.conninfo(), autocommit=True)
    plain.execute("BEGIN")
    time.sleep(0.6)
    with pytest.raises(psycopg.Error) as ended:
        plain.execute("SELECT 1")
    assert ended.value.sqlstate in {"25P03", "25P04"}
    plain.close()
    lease = make()
    lease.acquire()
    time.sleep(0.6)
    lease.check()


def test_the_leases_transactions_turn_jit_off(make: Make) -> None:
    lease = make()
    lease.acquire()
    assert lease._raw is not None
    assert lease._raw.execute("SHOW jit").fetchone() == ("off",)
    # The publication's connection is closed by the time publish() returns.
    assert "; SET LOCAL jit = off; " in pg_lease._PUBLISH
    lease.publish()


def test_an_idle_lease_holds_no_snapshot_and_no_transaction_id(
    make: Make, admin: psycopg.Connection[Any]
) -> None:
    """Otherwise a tenure of weeks would hold back vacuum for weeks."""

    def held(lease: PostgresLease) -> Any:
        return admin.execute(
            "SELECT state, backend_xid, backend_xmin FROM pg_stat_activity "
            "WHERE pid = %s",
            (_pid(lease),),
        ).fetchone()

    lease = make()
    lease.acquire()
    assert held(lease) == ("idle in transaction", None, None)
    lease.publish()
    lease.check()
    assert held(lease) == ("idle in transaction", None, None)


def test_the_lease_transaction_is_read_only(make: Make) -> None:
    lease = make()
    lease.acquire()
    raw = lease._raw
    assert raw is not None
    assert raw.execute("SHOW transaction_read_only").fetchone() == ("on",)


# --- Checking -------------------------------------------------------------------------


def test_a_check_fails_once_the_backend_is_gone_and_stays_failed(
    make: Make, admin: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = make()
    lease.acquire()
    lease.publish()
    lease.check()
    _terminate(admin, _pid(lease))
    assert _code(lease.check) == "data_unavailable"
    sent: list[str] = []
    real = pg_lease._ask

    def recording(pgconn: Any, text: str, wait: float) -> list[Any] | None:
        sent.append(text)
        return real(pgconn, text, wait)

    monkeypatch.setattr(pg_lease, "_ask", recording)
    assert _code(lease.check) == "data_unavailable"
    assert _code(lease.acquire) == "data_unavailable"
    assert _code(lease.publish) == "data_unavailable"
    assert _code(lambda: lease.ownership) == "data_unavailable"
    assert sent == []


def test_a_check_fails_when_the_lease_transaction_has_ended(make: Make) -> None:
    """The connection answers, but the lock went with the transaction."""
    lease = make()
    lease.acquire()
    raw = lease._raw
    assert raw is not None
    raw.execute("ROLLBACK")
    assert _code(lease.check) == "data_unavailable"


def test_a_probe_that_outlasts_its_bound_ends_the_lease(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = make(wait_ms=200)
    lease.acquire()
    monkeypatch.setattr(pg_lease, "_PROBE", "SELECT pg_catalog.pg_sleep(5)")
    started = time.monotonic()
    assert _code(lease.check) == "data_unavailable"
    assert time.monotonic() - started < 3


# --- Publication ----------------------------------------------------------------------


def test_publication_raises_the_epoch_by_one_and_names_the_run(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    assert _gate(admin) == (0, None)
    run = uuid4()
    first = make(run_id=run)
    assert _code(lambda: first.ownership) == "data_unavailable"
    assert _code(first.publish) == "data_unavailable"  # not acquired
    first = make(run_id=run)
    first.acquire()
    owned = first.publish()
    assert (owned.pid, owned.epoch, owned.run_id) == (_pid(first), 1, str(run))
    assert first.publish() is owned  # once
    assert first.ownership is owned
    assert _gate(admin) == (1, str(run))
    first.release()
    assert _gate(admin) == (1, str(run))  # the epoch stays
    lease_free(database)
    second = make()
    second.acquire()
    assert second.publish().epoch == 2


def test_publication_is_refused_once_the_lease_backend_is_gone(
    make: Make, admin: psycopg.Connection[Any]
) -> None:
    lease = make()
    lease.acquire()
    _terminate(admin, _pid(lease))
    assert _code(lease.publish) == "data_unavailable"
    assert _gate(admin) == (0, None)
    assert _code(lease.check) == "data_unavailable"


def test_publication_is_refused_when_another_session_holds_the_lease(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """The lock must be held by this lease's own backend: one taken over by
    another session, with this lease's connection still open, does not
    publish."""
    lease = make()
    lease.acquire()
    raw = lease._raw
    assert raw is not None
    raw.execute("ROLLBACK")
    raw.execute("BEGIN")
    with pg_connect(database.app.conninfo(), autocommit=True) as other:
        other.execute("BEGIN")
        assert other.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", LEASE_KEY
        ).fetchone() == (True,)
        assert _code(lease.publish) == "data_unavailable"
    assert _gate(admin) == (0, None)


def test_publication_waits_for_a_write_in_flight(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    lease = make()
    lease.acquire()
    done: list[Ownership] = []
    with pg_connect(database.app.conninfo(), autocommit=True) as writer:
        writer.execute("BEGIN")
        writer.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        thread = threading.Thread(
            target=lambda: done.append(lease.publish()), daemon=True
        )
        thread.start()
        _wait_until_blocked(admin)
        assert thread.is_alive() and not done
        assert _gate(admin) == (0, None)
        writer.execute("COMMIT")
    thread.join(5)
    assert [owned.epoch for owned in done] == [1]


def test_a_publication_queued_for_the_gate_is_refused_if_its_lease_died_meanwhile(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """Publication locks the gate in a statement of its own and reads the
    lease in the next. Were the update left to wait for the row itself, it
    would have judged the lease before the wait, and a holder that changes
    nothing gives it no reason to judge again."""
    lease = make()
    lease.acquire()
    codes: list[str] = []

    def publish() -> None:
        try:
            lease.publish()
            codes.append("published")
        except LeaseError as error:
            codes.append(error.code)

    with pg_connect(database.app.conninfo(), autocommit=True) as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        thread = threading.Thread(target=publish, daemon=True)
        thread.start()
        _wait_until_blocked(admin)
        _terminate(admin, _pid(lease))
        holder.execute("COMMIT")
    thread.join(10)
    assert codes == ["data_unavailable"]
    assert _gate(admin) == (0, None)


def test_publication_is_refused_with_the_triggers_switched_off(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """``session_replication_role = replica`` as a default of the role
    would let a publication past the gate's own rule: it is refused before
    the gate changes, the lease is given up, and with the default gone
    another lease publishes."""
    admin.execute(
        sql.SQL(
            "ALTER ROLE cairn_app IN DATABASE {} SET session_replication_role = replica"
        ).format(sql.Identifier(database.dbname))
    )
    lease = make()
    lease.acquire()
    assert _code(lease.publish) == "data_unavailable"
    assert _gate(admin) == (0, None)
    admin.execute(
        sql.SQL(
            "ALTER ROLE cairn_app IN DATABASE {} RESET session_replication_role"
        ).format(sql.Identifier(database.dbname))
    )
    lease_free(database)
    following = make()
    following.acquire()
    assert following.publish().epoch == 1


def test_the_lease_session_asks_the_server_to_notice_a_vanished_holder(
    make: Make,
) -> None:
    """Otherwise a holder lost to a crash or a partition keeps the lease
    for as long as the system's TCP defaults take, about two hours."""
    lease = make()
    lease.acquire()
    raw = lease._raw
    assert raw is not None
    assert [
        raw.execute(f"SHOW tcp_keepalives_{name}").fetchone()
        for name in ("idle", "interval", "count")
    ] == [("30",), ("10",), ("3",)]


# --- Interrupted --------------------------------------------------------------------


@pytest.mark.parametrize("step", ["acquire", "publish", "check"])
@pytest.mark.parametrize("when", ["before the answer", "after the answer"])
def test_an_interrupt_inside_the_lease_ends_it_and_frees_the_lock(
    make: Make,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    when: str,
) -> None:
    """Whatever escapes, a KeyboardInterrupt here, the lease is given up
    first: no lock is left held by an object nobody will use again, and
    the object says so. The interrupt lands either while the statement is
    out or once its answer is back and before the lease has recorded it:
    for publish() that is after the gate changed, and the next owner
    raises the epoch again."""
    lease = make()
    real = pg_lease._ask
    marker = {"acquire": "pg_try_advisory_xact_lock", "publish": "UPDATE", "check": ""}[
        step
    ]
    armed = [False]

    def interrupting(pgconn: Any, text: str, wait: float) -> list[Any] | None:
        if armed[0] and marker in text:
            if when == "after the answer":
                real(pgconn, text, wait)
            raise KeyboardInterrupt
        return real(pgconn, text, wait)

    monkeypatch.setattr(pg_lease, "_ask", interrupting)
    if step != "acquire":
        lease.acquire()
    if step == "check":
        lease.publish()
    before = _gate(admin)[0]
    armed[0] = True
    with pytest.raises(KeyboardInterrupt):
        getattr(lease, step)()
    armed[0] = False
    moved = step == "publish" and when == "after the answer"
    assert _gate(admin)[0] == before + moved
    assert _code(lease.acquire) == "data_unavailable"
    assert _code(lease.check) == "data_unavailable"
    assert _code(lease.publish) == "data_unavailable"
    assert _code(lambda: lease.ownership) == "data_unavailable"
    assert lease._raw is None
    lease_free(database)
    following = make()
    following.acquire()
    assert following.publish().epoch == before + moved + 1


@pytest.mark.parametrize("step", ["release", "check"])
@pytest.mark.parametrize("when", ["before the close", "after the close"])
def test_an_interrupt_at_the_close_leaves_a_release_that_closes_the_session(
    make: Make,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    when: str,
) -> None:
    """The connection is forgotten only once its close has returned, so
    release() can be called again; closing it twice does nothing. The lease
    is dead from the first attempt."""
    lease = make()
    lease.acquire()
    lease.publish()
    pid = _pid(lease)
    raw = lease._raw
    assert raw is not None
    real = raw.close

    def interrupted() -> None:
        if when == "after the close":
            real()
        raise KeyboardInterrupt

    if step == "check":
        monkeypatch.setattr(pg_lease, "_ask", lambda *_: None)
    with monkeypatch.context() as patched:
        patched.setattr(raw, "close", interrupted)
        with pytest.raises(KeyboardInterrupt):
            getattr(lease, step)()
    for refused in (lease.acquire, lease.check, lease.publish):
        assert _code(refused) == "data_unavailable"
    assert _code(lambda: lease.ownership) == "data_unavailable"
    lease.release()
    assert raw.closed
    assert lease._raw is None
    _wait_until_gone(admin, pid)
    monkeypatch.undo()
    make().acquire()


def test_an_interrupt_at_any_line_leaves_a_release_that_closes_the_session(
    make: Make, database: PostgresDatabase
) -> None:
    """Every line that opens, takes and ends the lease connection,
    interrupted in turn: release() then closes the session. The methods
    that hold the lease's own lock are left out: the tracer can raise
    between a ``with`` body and its exit, where no signal is delivered."""

    traced = {
        method.__code__
        for method in (
            PostgresLease._connect,
            PostgresLease._take,
            PostgresLease._end,
        )
    }

    def run(lease: PostgresLease, stop: int) -> int:
        """Interrupts the ``stop``-th line; the number of lines run."""
        seen = 0

        def trace(frame: FrameType, event: str, _arg: object) -> Any:
            nonlocal seen
            if frame.f_code not in traced:
                return None
            if event == "line":
                seen += 1
                if seen == stop:
                    raise KeyboardInterrupt
            return trace

        previous = sys.gettrace()
        sys.settrace(trace)
        try:
            lease.acquire()
            lease.release()
        finally:
            sys.settrace(previous)
        return seen

    total = run(make(), 0)
    assert total > 20
    opened: list[psycopg.Connection[Any]] = []
    connect = psycopg.connect

    def recording(**keywords: Any) -> psycopg.Connection[Any]:
        opened.append(connect(**keywords))
        return opened[-1]

    for stop in range(1, total + 1):
        lease_free(database)
        lease = make()
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(psycopg, "connect", recording)
            with pytest.raises(KeyboardInterrupt):
                run(lease, stop)
            lease.release()
        assert all(raw.closed for raw in opened), stop
    assert opened


def _holds_the_lease(admin: psycopg.Connection[Any], pid: int) -> bool:
    row = admin.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
        "AND classid::bigint = %s AND objid::bigint = %s AND pid = %s AND granted)",
        (*LEASE_KEY, pid),
    ).fetchone()
    assert row is not None
    return bool(row[0])


@pytest.mark.parametrize("step", ["acquire", "publish", "check"])
def test_a_second_interrupt_at_any_line_leaves_no_lease_that_claims_to_be_held(
    make: Make,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    """Every line of ``step``, interrupted in turn, with a second interrupt
    on entry to ``_end``, before the lease is marked dead: whatever the lease
    then answers as held or published, the server must still show it held.
    ``with`` lines are left out: the tracer can raise between a body and its
    exit, where no signal is delivered."""
    traced = {
        function.__code__: inspect.getsourcelines(function)
        for function in (
            getattr(PostgresLease, step),
            PostgresLease._connect,
            PostgresLease._take,
            PostgresLease._publish,
            pg_lease._ask,
        )
    }

    def run(lease: PostgresLease, stop: int) -> int:
        """Interrupts the ``stop``-th line; the number of lines run."""
        seen = 0

        def trace(frame: FrameType, event: str, _arg: object) -> Any:
            nonlocal seen
            if frame.f_code not in traced:
                return None
            lines, first = traced[frame.f_code]
            if event == "line" and not lines[
                frame.f_lineno - first
            ].lstrip().startswith("with "):
                seen += 1
                if seen == stop:
                    raise KeyboardInterrupt
            return trace

        previous = sys.gettrace()
        sys.settrace(trace)
        try:
            getattr(lease, step)()
        finally:
            sys.settrace(previous)
        return seen

    def prepared() -> PostgresLease:
        lease = make()
        if step != "acquire":
            lease.acquire()
        if step == "check":
            lease.publish()
        return lease

    def interrupted(_lease: PostgresLease) -> None:
        raise KeyboardInterrupt

    opened: list[psycopg.Connection[Any]] = []
    connect = psycopg.connect

    def recording(**keywords: Any) -> psycopg.Connection[Any]:
        opened.append(connect(**keywords))
        return opened[-1]

    monkeypatch.setattr(psycopg, "connect", recording)
    lease = prepared()
    total = run(lease, 0)
    lease.release()
    assert total > 5
    for stop in range(1, total + 1):
        lease = prepared()
        with monkeypatch.context() as patched:
            patched.setattr(PostgresLease, "_end", interrupted)
            with pytest.raises(KeyboardInterrupt):
                run(lease, stop)
        # Asked of the server, by the identity the lease recorded.
        held = lease._holder is not None and _holds_the_lease(admin, lease._holder[0])
        for claim in ("ownership", "holder"):
            try:
                getattr(lease, claim)
            except LeaseError:
                continue
            assert held, stop
        # Asked last, on a lease that a fresh acquire() would connect.
        if lease._raw is not None:
            try:
                lease.acquire()
            except LeaseError:
                pass
            else:
                assert held, stop
        raw = lease._raw
        lease.release()
        assert raw is None or raw.closed, stop
        # Publication's own session, interrupted outside its round trip,
        # holds nothing and ends with the frame that held it.
        for left in opened:
            left.close()
        opened.clear()
        if lease._holder is not None:
            _wait_until_gone(admin, lease._holder[0])


@pytest.mark.parametrize("step", ["acquire", "publish"])
def test_an_interrupt_between_an_answer_and_its_record_ends_the_lease(
    make: Make,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    """Past the statement and its answer, where the method reads the
    result and installs what it learned: an interrupt there too leaves no
    live lease that believes it holds, or has published, nothing."""
    lease = make()
    if step == "publish":
        lease.acquire()
    real = pg_lease._text
    calls = [0]

    def interrupting(result: Any, column: int) -> str:
        calls[0] += 1
        if calls[0] == 1:
            raise KeyboardInterrupt
        return real(result, column)

    monkeypatch.setattr(pg_lease, "_text", interrupting)
    with pytest.raises(KeyboardInterrupt):
        getattr(lease, step)()
    monkeypatch.undo()
    assert lease._raw is None
    assert _code(lambda: lease.ownership) == "data_unavailable"
    lease_free(database)
    following = make()
    following.acquire()
    following.publish()


def test_publication_gives_up_at_its_bound_and_ends_the_lease(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    lease = make(publish_wait_ms=200)
    lease.acquire()
    with pg_connect(database.app.conninfo(), autocommit=True) as writer:
        writer.execute("BEGIN")
        writer.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        assert _code(lease.publish) == "data_unavailable"
    assert _gate(admin) == (0, None)
    lease_free(database)
    make().acquire()  # the refused lease let go


def test_publication_requires_utf8_on_its_own_session(
    make: Make, admin: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate is not changed from a session in another encoding."""
    lease = make()
    lease.acquire()
    real = psycopg.connect

    def latin(**keywords: Any) -> psycopg.Connection[Any]:
        return real(**{**keywords, "client_encoding": "LATIN1"})

    monkeypatch.setattr(psycopg, "connect", latin)
    assert _code(lease.publish) == "data_unavailable"
    monkeypatch.undo()
    assert _gate(admin) == (0, None)


@pytest.mark.parametrize(
    "postgres_empty_database", [EmptyDatabase(encoding="LATIN1")], indirect=True
)
def test_a_database_in_another_encoding_refuses_the_lease(
    postgres_empty_database: PostgresDatabase,
) -> None:
    lease = PostgresLease(postgres_empty_database.app.login(), run_id=uuid4())
    with pytest.raises(LeaseError) as caught:
        lease.acquire()
    # The refusal keeps its own code, as the detail of data_unavailable.
    assert (caught.value.code, caught.value.detail) == (
        "data_unavailable",
        "server_encoding_not_utf8",
    )
    assert caught.value.__context__ is None and caught.value.__cause__ is None


# --- The lease session's identity (plan slice 4, PR D, G6) ------------------------


def test_a_lease_session_that_is_not_the_role_is_refused_before_the_key(
    database: PostgresDatabase, make: Make
) -> None:
    """As the owner role, a lease asked to be the application role is
    refused with store_role_mismatch, even while another lease holds the
    key: the identity comes first."""
    holder = make()
    holder.acquire()
    lease = PostgresLease(database.owner.login(), run_id=uuid4(), role="cairn_app")
    try:
        with pytest.raises(LeaseError) as caught:
            lease.acquire()
    finally:
        lease.release()
    assert (caught.value.code, caught.value.detail) == (
        "data_unavailable",
        "store_role_mismatch",
    )
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    holder.check()


def test_a_role_default_that_changes_current_user_is_refused(
    database: PostgresDatabase,
) -> None:
    """``SET role`` as a role default makes current_user another role than
    session_user. Scratch roles, made and dropped here, stand for the
    application role, so no real role gains a membership: a login and a
    role it may become."""
    login_role = f"cairn_test_login_{uuid4().hex[:12]}"
    other = f"cairn_test_become_{uuid4().hex[:12]}"
    password = uuid4().hex
    with pg_connect(database.conninfo(), autocommit=True) as admin:
        verifier = admin.pgconn.encrypt_password(
            password.encode(), login_role.encode(), b"scram-sha-256"
        )
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(login_role), sql.Literal(verifier.decode())
            )
        )
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(other)))
        try:
            admin.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(database.dbname), sql.Identifier(login_role)
                )
            )
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(other), sql.Identifier(login_role)
                )
            )
            # In this database only: a setting for every database is shared
            # state, which a migration in another worker's database refuses to
            # see change while it runs.
            admin.execute(
                sql.SQL("ALTER ROLE {} IN DATABASE {} SET role = {}").format(
                    sql.Identifier(login_role),
                    sql.Identifier(database.dbname),
                    sql.Literal(other),
                )
            )
            login = dataclasses.replace(
                database.app.login(), user=login_role, password=Secret(password)
            )
            lease = PostgresLease(login, run_id=uuid4())
            try:
                with pytest.raises(LeaseError) as caught:
                    lease.acquire()
            finally:
                lease.release()
        finally:
            admin.execute(
                sql.SQL("REVOKE CONNECT ON DATABASE {} FROM {}").format(
                    sql.Identifier(database.dbname), sql.Identifier(login_role)
                )
            )
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login_role)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(other)))
    assert caught.value.detail == "store_role_mismatch"


# --- The fence statement ----------------------------------------------------------------


def _fence(session: psycopg.Connection[Any], ownership: Ownership) -> bool:
    """A write admission's fence on ``session``, which is left inside the
    transaction, holding the gate."""
    session.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
    session.execute("SET LOCAL search_path = pg_catalog, cairn")
    results = pg_lease._ask(session.pgconn, fence_statements(ownership), 10)
    assert results is not None
    return owned(ownership, results)


def _session(database: PostgresDatabase) -> psycopg.Connection[Any]:
    return pg_connect(database.app.conninfo(), autocommit=True)


def test_the_fence_reads_the_gate_and_the_lease(
    make: Make, database: PostgresDatabase
) -> None:
    lease = make()
    lease.acquire()
    mine = lease.publish()
    with _session(database) as session:
        assert _fence(session, mine)
        # It is the gate: a second session waits for it.
        with _session(database) as second:
            second.execute("SET lock_timeout = 200")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                second.execute(fence_statements(mine).encode())
        session.execute("ROLLBACK")
        for other in (
            dataclasses.replace(mine, epoch=mine.epoch + 1),
            dataclasses.replace(mine, epoch=mine.epoch - 1),
            dataclasses.replace(mine, run_id=str(uuid4())),
        ):
            assert not _fence(session, other)
            session.execute("ROLLBACK")


def test_the_fence_tells_the_lease_transaction_from_another_with_its_pid(
    make: Make, database: PostgresDatabase
) -> None:
    """A backend identifier is reused. The lock must be held by the very
    transaction that took it: the same backend incarnation and the same
    virtual transaction."""
    lease = make()
    lease.acquire()
    mine = lease.publish()
    number, _, local = mine.vxid.partition("/")
    with _session(database) as session:
        for other in (
            dataclasses.replace(mine, pid=session.info.backend_pid),
            dataclasses.replace(mine, vxid=f"{number}/{int(local) + 1}"),
            dataclasses.replace(mine, started=str(int(mine.started) + 1).zfill(20)),
        ):
            assert not _fence(session, other)
            session.execute("ROLLBACK")
        assert _fence(session, mine)


def test_a_lease_held_by_another_role_never_matches(
    admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """``cairn_app`` is shown no start time of another role's backend, so a
    fence cannot match a lease it did not take, whatever identity it is
    handed."""
    with pg_connect(database.owner.conninfo()) as holder:
        assert holder.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", LEASE_KEY
        ).fetchone() == (True,)
        row = admin.execute(
            "SELECT l.virtualtransaction, to_char(a.backend_start AT TIME ZONE "
            "'UTC', 'YYYYMMDDHH24MISSUS') FROM pg_locks l JOIN pg_stat_activity a "
            "ON a.pid = l.pid WHERE l.pid = %s AND l.locktype = 'advisory'",
            (holder.info.backend_pid,),
        ).fetchone()
        assert row is not None
        theirs = Ownership(holder.info.backend_pid, row[0], row[1], 0, str(uuid4()))
        with _session(database) as session:
            session.execute("BEGIN")
            results = pg_lease._ask(session.pgconn, fence_statements(theirs), 10)
            assert results is not None
            assert results[1].get_value(0, 0) == b"f"


def test_an_operator_planted_in_cairn_does_not_decide_the_fence(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """Under the store's search path, which holds ``cairn``, an operator
    there for the very types of a comparison would be chosen over
    pg_catalog's wherever the built-in needs a cast. Every comparison of
    the lease names pg_catalog's."""
    for left, right in (("pg_catalog.oid", "integer"), ("text", "text")):
        admin.execute(
            f"CREATE FUNCTION cairn.never({left}, {right}) RETURNS boolean "
            "LANGUAGE sql AS 'SELECT false'"
        )
        admin.execute(
            f"CREATE OPERATOR cairn.= (LEFTARG = {left}, RIGHTARG = {right}, "
            "FUNCTION = cairn.never)"
        )
    lease = make()
    lease.acquire()
    mine = lease.publish()
    with _session(database) as session:
        session.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
        session.execute(
            "SET LOCAL search_path = pg_catalog, cairn, cairn_index, pg_temp"
        )
        # The planted operator is what an unqualified comparison finds.
        assert session.execute("SELECT 1::oid = 1").fetchone() == (False,)
        results = pg_lease._ask(session.pgconn, fence_statements(mine), 10)
        assert results is not None and owned(mine, results)


def test_a_writer_that_queued_for_the_gate_is_refused_if_its_lease_died_meanwhile(
    make: Make, admin: psycopg.Connection[Any], database: PostgresDatabase
) -> None:
    """The lease is sampled after the gate is locked, not before the wait
    for it: a holder that changes nothing in the gate row leaves the epoch
    and the run identifier as they were, and only the lease tells."""
    lease = make()
    lease.acquire()
    mine = lease.publish()
    answers: list[bool] = []
    with _session(database) as holder, _session(database) as writer:
        holder.execute("BEGIN")
        holder.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        thread = threading.Thread(
            target=lambda: answers.append(_fence(writer, mine)), daemon=True
        )
        thread.start()
        _wait_until_blocked(admin)
        assert thread.is_alive()
        _terminate(admin, mine.pid)
        holder.execute("COMMIT")
        thread.join(5)
        assert answers == [False]


@pytest.mark.parametrize(
    "change",
    [
        {"pid": 0},
        {"pid": -1},
        {"pid": 2**31},
        {"pid": True},
        {"pid": "1"},
        {"vxid": "1/2' OR '1'='1"},
        {"vxid": 3},
        {"vxid": "-1/2"},
        {"started": "2026"},
        {"started": "2026112809000000000x"},
        {"started": None},
    ],
)
def test_the_fence_takes_an_identity_of_the_expected_form_only(
    change: dict[str, Any],
) -> None:
    sound = Ownership(1, "4/17", "20261128090000000000", 1, str(uuid4()))
    fence_statements(sound)
    with pytest.raises(ValueError):
        fence_statements(dataclasses.replace(sound, **change))


# --- What a failure shows ---------------------------------------------------------------


def test_a_failed_connection_shows_nothing_of_the_login(
    database: PostgresDatabase,
) -> None:
    login = dataclasses.replace(
        database.app.login(), password=Secret("not-the-password-0f3a")
    )
    lease = PostgresLease(login, run_id=uuid4())
    with pytest.raises(LeaseError) as caught:
        lease.acquire()
    error = caught.value
    assert error.code == "data_unavailable"
    assert error.__cause__ is None and error.__context__ is None
    assert "not-the-password-0f3a" not in repr(error) + str(error)


@pytest.mark.parametrize(
    "options",
    [
        {"run_id": "11111111-1111-4111-8111-111111111111"},
        {"run_id": uuid4(), "wait_ms": 0},
        {"run_id": uuid4(), "wait_ms": 2**31},
        {"run_id": uuid4(), "publish_wait_ms": True},
    ],
)
def test_a_lease_refuses_what_it_cannot_put_in_a_statement(
    database: PostgresDatabase, options: dict[str, Any]
) -> None:
    with pytest.raises((TypeError, ValueError)):
        PostgresLease(database.app.login(), **options)


def test_a_lease_takes_a_login_not_a_connection_string() -> None:
    with pytest.raises(TypeError):
        PostgresLease("host=127.0.0.1 dbname=cairn", run_id=uuid4())  # type: ignore[arg-type]


# --- The lease's own statements -----------------------------------------------------


def test_the_lease_sends_only_its_listed_statements() -> None:
    """Every text handed to ``_ask`` is one of the module's constants, as
    it stands or through ``format``, and the list names them all."""
    names = {
        name
        for name, value in vars(pg_lease).items()
        if isinstance(value, str) and value in OWN_STATEMENTS
    }
    assert len(names) == len(OWN_STATEMENTS)
    sent: set[str] = set()
    tree = ast.parse(inspect.getsource(pg_lease))
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_ask"
        ):
            continue
        text = node.args[1]
        if (
            isinstance(text, ast.Call)
            and isinstance(text.func, ast.Attribute)
            and text.func.attr == "format"
        ):
            text = text.func.value
        assert isinstance(text, ast.Name), ast.dump(text)
        sent.add(text.id)
    assert sent == names
    # And nothing reaches the server another way.
    source = inspect.getsource(pg_lease)
    assert source.count(".execute(") == source.count("generators.execute(") == 1
    assert source.count("send_query") == 1


def test_the_unpublished_holder_is_proven_on_the_writing_transaction(
    make: Make,
    database: PostgresDatabase,
) -> None:
    lease = make()
    with pytest.raises(LeaseError):
        _ = lease.holder
    lease.acquire()
    holder = lease.holder
    pid, vxid, started = holder
    backend, _, transaction = vxid.partition("/")
    with _session(database) as writer:
        with pytest.raises(LeaseError):
            pg_lease.require_holder(writer, holder)
        with writer.transaction():
            assert writer.info.backend_pid != pid
            pg_lease.require_holder(writer, holder)
            for other in (
                (writer.info.backend_pid, vxid, started),
                (pid, f"{backend}/{int(transaction) + 1}", started),
                (pid, vxid, str(int(started) + 1).zfill(20)),
            ):
                with pytest.raises(LeaseError):
                    pg_lease.require_holder(writer, other)
            lease.release()
            lease_free(database)
            replacement = make()
            replacement.acquire()
            with pytest.raises(LeaseError):
                pg_lease.require_holder(writer, holder)
            pg_lease.require_holder(writer, replacement.holder)
    with pytest.raises(LeaseError):
        _ = lease.holder
