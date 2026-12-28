"""Statements written by the serving process's nightly step, on a PostgreSQL
store: which facts it asks about, what it writes and queues, what its file
counts, and what stops it."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from support import catalogue_rows
from test_derive_descriptors import (
    NOW,
    PRINCIPAL_ID,
    REALM,
    STATEMENTS,
    Stub,
    _app_login,
    _derived,
    _events,
    _ingest,
    _invalidate,
    _long,
    _statements,
    _superuser,
    _transactions,
    _verify,
    data,
)

from cairn.catalogue.audit import Classification
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.pg_privileges import session_may_insert
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.operations import derive_descriptors as derive
from cairn.runtime import dreaming_statements
from cairn.runtime.config import DreamingStatementsConfig
from cairn.runtime.dreaming import DreamingStopped
from cairn.runtime.dreaming_statements import STATE_FILE, write_statements
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import configure_logging

__all__ = ["data"]  # the fixture

pytestmark = pytest.mark.postgres

# Facts are recorded at NOW; a night's run is a little later.
NIGHT = NOW + timedelta(minutes=20)
SAID = "The kiln in hall seven was relined with new brick."


def _settings(**fields: Any) -> DreamingStatementsConfig:
    given: dict[str, Any] = {
        "realm": REALM,
        "principal": str(PRINCIPAL_ID),
        "send_to": "127.0.0.1",
        "monthly_requests": 100,
    }
    return DreamingStatementsConfig(**(given | fields))


def _night(
    data: Path,
    provider: Any,
    *,
    now: datetime = NIGHT,
    clock: Any = None,
    stopping: threading.Event | None = None,
    check_lease: Any = lambda: None,
    **fields: Any,
) -> list[dict[str, Any]]:
    """One night's step; the lines it logged."""
    log = StringIO()
    write_statements(
        _transactions(data),
        settings=_settings(**fields),
        model="small",
        provider=lambda: provider,
        data=data,
        clock=clock or (lambda: now),
        stopping=stopping or threading.Event(),
        may_insert=lambda: session_may_insert(_app_login(data), derive.TABLE),
        check_lease=check_lease,
        uuid_factory=uuid4,
        logger=configure_logging(log),
    )
    return [json.loads(line) for line in log.getvalue().splitlines()]


def _state(data: Path) -> dict[str, Any]:
    held: dict[str, Any] = json.loads((data / "dreaming" / STATE_FILE).read_text())
    return held


def _queued(data: Path) -> list[tuple[Any, ...]]:
    return catalogue_rows.rows(
        data, "SELECT fact_id, kind FROM projection_outbox ORDER BY fact_id"
    )


def _recorded(data: Path, fact_id: str, at: datetime) -> None:
    with _superuser(data) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            "UPDATE cairn.facts SET recorded_at = %s WHERE fact_id = %s",
            (canonical_timestamp(at), fact_id),
        )


def _clear_queue(data: Path) -> None:
    with _superuser(data) as connection:
        connection.execute("DELETE FROM cairn.projection_outbox")


def _asked(stub: Stub) -> list[str]:
    return [str(sent["messages"][1]["content"]) for sent in stub.sent]  # type: ignore[index]


def test_a_new_long_fact_gets_statements_and_is_queued_for_the_index(
    data: Path,
) -> None:
    body = _long("The kiln in hall seven was relined with new brick.")
    fact = _ingest(data, body)
    _clear_queue(data)
    stub = Stub(_statements(SAID))
    (line,) = _night(data, stub)
    assert _asked(stub) == [body]
    ((described, recipe, principal, stored, _),) = _derived(data)
    assert (described, recipe, principal) == (fact, STATEMENTS.name, str(PRINCIPAL_ID))
    assert json.loads(bytes(stored)) == {"statements": [SAID]}
    assert _events(data) == 1
    # The row repair-index would write, so that delivery embeds the statements.
    assert _queued(data) == [(fact, "fact-rebuild")]
    assert _state(data) == {
        "schema": "cairn.dreaming-statements-state/v1",
        "month": "2026-12",
        "requests": 1,
        "cursor": [canonical_timestamp(NOW), fact],
        "stopped_on": "",
    }
    assert (line["event"], line["figures"]) == (
        "dreaming_statements_completed",
        {
            "candidates": 1,
            "requests": 1,
            "described": 1,
            "refused": 0,
            "month_requests": 1,
            "month_ceiling_reached": 0,
        },
    )
    assert "kiln" not in json.dumps(line) + json.dumps(_state(data))
    _verify(data)


def test_a_fact_with_a_row_in_the_queue_is_queued_all_the_same(data: Path) -> None:
    """Delivery may have read the fact for the row it has, before the
    statements were there, and would confirm that row without them."""
    fact = _ingest(data, _long("The kiln is in hall seven."))
    assert [row[0] for row in _queued(data)] == [fact]
    _night(data, Stub(_statements(SAID)))
    assert sorted(row[1] for row in _queued(data)) == ["fact-ingested", "fact-rebuild"]


def test_a_night_asks_about_the_oldest_first_and_the_next_goes_on(data: Path) -> None:
    facts = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(3)
    )
    older = _ingest(data, _long("The oldest kiln is in hall one."))
    _recorded(data, older, NOW - timedelta(days=1))
    stub = Stub()
    answers = [_statements(SAID) for _ in range(4)]
    stub.answers = list(answers)
    (first,) = _night(data, stub, nightly_requests=2)
    # By time, then by fact ID among facts of one moment.
    assert [row[0] for row in _derived(data)] == sorted([older, facts[0]])
    assert first["figures"]["requests"] == 2
    (second,) = _night(data, stub, nightly_requests=2)
    assert len(_derived(data)) == 4 and second["figures"]["candidates"] == 2
    (third,) = _night(data, stub, nightly_requests=2)
    assert third["figures"]["candidates"] == 0 and len(stub.sent) == 4
    assert _state(data)["requests"] == 4


def test_what_is_never_asked_about(data: Path) -> None:
    old = _ingest(data, _long("Recorded before the first night's window."))
    _recorded(
        data, old, NIGHT - timedelta(days=dreaming_statements.START_DAYS, seconds=1)
    )
    fresh = _ingest(data, _long("Recorded within the last minute."))
    _recorded(
        data, fresh, NIGHT - timedelta(seconds=dreaming_statements.SETTLE_SECONDS - 1)
    )
    later = _ingest(data, _long("Valid from tomorrow."))
    with _superuser(data) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            "UPDATE cairn.facts SET valid_from = %s WHERE fact_id = %s",
            (canonical_timestamp(NIGHT + timedelta(seconds=1)), later),
        )
    _ingest(data, _long("Restricted."), Classification.RESTRICTED)
    _ingest(data, "Short.")
    _invalidate(data, _ingest(data, _long("Invalidated.")))
    ended = _ingest(data, _long("No longer valid."))
    with _superuser(data) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            "UPDATE cairn.facts SET valid_to = %s WHERE fact_id = %s",
            (canonical_timestamp(NIGHT), ended),
        )
    described = _ingest(data, _long("Has statements already."))
    derive.derive(
        _transactions(data),
        Stub(_statements(SAID)),
        realm=REALM,
        principal=PRINCIPAL_ID,
        recipe=STATEMENTS,
        model="small",
        limit=None,
        max_requests=1,
        include_restricted=False,
        dry_run=False,
        may_insert=lambda: True,
        candidates=[(described, "internal", 400)],
    )
    stub = Stub()
    (line,) = _night(data, stub)
    assert stub.sent == [] and line["figures"]["candidates"] == 0
    assert not (data / "dreaming" / STATE_FILE).exists()
    # A night later the fresh one is old enough and the other is valid.
    stub = Stub(_statements(SAID), _statements(SAID))
    _night(data, stub, now=NIGHT + timedelta(days=1))
    assert len(stub.sent) == 2 and len(_derived(data)) == 3


def test_the_month_s_ceiling_stops_the_step_until_the_next_month(data: Path) -> None:
    for n in range(4):
        _ingest(data, _long(f"Kiln {n} is in hall seven."))
    stub = Stub(*[_statements(SAID) for _ in range(4)])
    (first,) = _night(data, stub, monthly_requests=3)
    assert first["figures"] | {"requests": 3, "month_requests": 3} == first["figures"]
    (second,) = _night(data, stub, monthly_requests=3)
    assert second["figures"] == {
        "candidates": 0,
        "requests": 0,
        "described": 0,
        "refused": 0,
        "month_requests": 3,
        "month_ceiling_reached": 1,
    }
    assert len(stub.sent) == 3
    january = datetime(2027, 1, 1, 0, 0, 1, tzinfo=NOW.tzinfo)
    _recorded(data, _ingest(data, _long("A fact of the new year.")), january)
    (third,) = _night(
        data, stub, now=january + timedelta(minutes=20), monthly_requests=3
    )
    # The one left from December first: the cursor does not start again.
    assert third["figures"]["requests"] == 2
    assert (_state(data)["month"], _state(data)["requests"]) == ("2027-01", 2)


def test_a_refused_answer_is_asked_for_once(data: Path) -> None:
    refused, kept = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(2)
    )
    stub = Stub(derive.Answer(content="not json"), _statements(SAID))
    (line,) = _night(data, stub)
    assert [row[0] for row in _derived(data)] == [kept]
    assert (line["event"], line["figures"]["refused"]) == (
        "dreaming_statements_completed",
        1,
    )
    assert _state(data)["cursor"][1] == kept
    (again,) = _night(data, stub)
    assert again["figures"]["candidates"] == 0 and len(stub.sent) == 2


def test_a_provider_failure_stops_the_night_and_the_next_asks_again(
    data: Path,
) -> None:
    first, second, third = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(3)
    )
    down = derive.Answer(code="provider_unavailable", fatal=True)
    stub = Stub(_statements(SAID), down)
    (line,) = _night(data, stub)
    assert (line["event"], line["adapter_code"]) == (
        "dreaming_statements_failed",
        "provider_unavailable",
    )
    assert line["figures"] | {"requests": 2, "described": 1} == line["figures"]
    assert _state(data) == _state(data) | {
        "requests": 2,
        "cursor": [canonical_timestamp(NOW), first],
        "stopped_on": second,
    }
    stub.answers = [_statements(SAID), _statements(SAID)]
    _night(data, stub)
    assert [row[0] for row in _derived(data)] == [first, second, third]
    assert (_state(data)["requests"], _state(data)["stopped_on"]) == (4, "")


def test_a_fact_whose_request_fails_two_nights_running_is_passed(data: Path) -> None:
    """A provider can refuse one fact for ever: its length, a content filter."""
    first, second = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(2)
    )
    refused = derive.Answer(code="provider_bad_request", fatal=True)
    stub = Stub(refused, refused, _statements(SAID))
    _night(data, stub)
    assert _state(data)["stopped_on"] == first
    _night(data, stub)
    assert _state(data) == _state(data) | {
        "cursor": [canonical_timestamp(NOW), first],
        "stopped_on": "",
    }
    _night(data, stub)
    assert [row[0] for row in _derived(data)] == [second]
    asked = _asked(stub)
    assert len(asked) == 3 and asked[0] == asked[1] != asked[2]


def test_a_provider_that_cannot_be_reached_passes_no_fact(data: Path) -> None:
    fact = _ingest(data, _long("The kiln is in hall seven."))
    unsent = derive.Answer(code="provider_unavailable", fatal=True, sent=False)
    stub = Stub(unsent, unsent, unsent, _statements(SAID))
    for _ in range(3):
        _night(data, stub)
        assert (_state(data)["requests"], _state(data)["stopped_on"]) == (0, "")
    _night(data, stub)
    assert [row[0] for row in _derived(data)] == [fact]


def test_a_stopping_server_ends_the_night_and_keeps_its_place(data: Path) -> None:
    first, _ = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(2)
    )
    stopping = threading.Event()
    stub = Stub(_statements(SAID))
    stub.after = stopping
    with pytest.raises(DreamingStopped):
        _night(data, stub, stopping=stopping)
    assert [row[0] for row in _derived(data)] == [first]
    assert _state(data) == _state(data) | {
        "requests": 1,
        "cursor": [canonical_timestamp(NOW), first],
    }
    stopping.set()
    with pytest.raises(DreamingStopped):
        _night(data, stub, stopping=stopping)
    assert len(stub.sent) == 1


def test_a_stop_during_the_last_request_leaves_no_line(data: Path) -> None:
    fact = _ingest(data, _long("The kiln is in hall seven."))
    stopping = threading.Event()
    stub = Stub(_statements(SAID))
    stub.after = stopping
    with pytest.raises(DreamingStopped):
        _night(data, stub, stopping=stopping)
    assert [row[0] for row in _derived(data)] == [fact]
    assert _state(data)["cursor"][1] == fact


def test_the_whole_night_is_counted_before_anything_is_sent(data: Path) -> None:
    for n in range(3):
        _ingest(data, _long(f"Kiln {n} is in hall seven."))
    seen: list[int] = []

    class Looking(Stub):
        def complete(self, payload: dict[str, object]) -> derive.Answer:
            seen.append(_state(data)["requests"])
            return super().complete(payload)

    down = derive.Answer(code="provider_unavailable", fatal=True)
    _night(data, Looking(_statements(SAID), down))
    assert seen == [3, 3] and _state(data)["requests"] == 2


def test_a_night_that_fails_keeps_what_it_did_and_counts_what_it_sent(
    data: Path,
) -> None:
    """Whatever ends it: here a store that fails on the second fact, after
    the first answer was refused. That fact is not asked about again."""
    refused, _ = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(2)
    )

    class Failing(Stub):
        def complete(self, payload: dict[str, object]) -> derive.Answer:
            if self.sent:
                raise RuntimeError("the store, the network, anything")
            return super().complete(payload)

    stub = Failing(derive.Answer(content="not json"))
    with pytest.raises(RuntimeError):
        _night(data, stub)
    assert _state(data) == _state(data) | {
        "requests": 1,
        "cursor": [canonical_timestamp(NOW), refused],
    }
    again = Stub(_statements(SAID))
    _night(data, again)
    assert len(again.sent) == 1 and len(_derived(data)) == 1


def test_a_server_that_lost_the_lease_leaves_the_state_file_alone(data: Path) -> None:
    """Its successor may have written the file since: the whole night stays
    counted, and nothing more is sent or written."""
    for n in range(3):
        _ingest(data, _long(f"Kiln {n} is in hall seven."))
    checks: list[int] = []

    def lost() -> None:
        checks.append(1)
        if len(checks) > 2:
            raise LeaseError("lease_lost")

    stub = Stub(_statements(SAID))
    with pytest.raises(LeaseError):
        _night(data, stub, check_lease=lost)
    assert len(stub.sent) == 1 and _derived(data) == []
    assert _state(data) == _state(data) | {
        "requests": 3,
        "cursor": [canonical_timestamp(NOW - timedelta(days=7) + (NIGHT - NOW)), ""],
    }


def test_a_server_without_the_lease_does_not_count_a_night(data: Path) -> None:
    """Not even the reservation: the file may be its successor's by now."""
    _ingest(data, _long("The kiln is in hall seven."))
    directory = data / "dreaming"
    directory.mkdir()
    theirs = json.dumps(
        {
            "schema": "cairn.dreaming-statements-state/v1",
            "month": "2026-12",
            "requests": 7,
            "cursor": [canonical_timestamp(NOW - timedelta(days=1)), ""],
            "stopped_on": "",
        }
    )
    (directory / STATE_FILE).write_text(theirs)

    def lost() -> None:
        raise LeaseError("lease_lost")

    stub = Stub()
    with pytest.raises(LeaseError):
        _night(data, stub, check_lease=lost)
    assert stub.sent == [] and (directory / STATE_FILE).read_text() == theirs
    assert [p.name for p in directory.iterdir()] == [STATE_FILE]


def test_a_lease_lost_at_the_very_end_fails_the_night(data: Path) -> None:
    """The last look at the lease is with the state file ready to take its
    name: lost there, the old file stays and no completion is logged."""
    _ingest(data, _long("The kiln is in hall seven."))
    checks: list[int] = []

    def lost() -> None:
        checks.append(1)
        if len(checks) > 3:
            raise LeaseError("lease_lost")

    stub = Stub(_statements(SAID))
    with pytest.raises(LeaseError):
        _night(data, stub, check_lease=lost)
    assert len(_derived(data)) == 1
    assert _state(data) == _state(data) | {"requests": 1, "stopped_on": ""}
    assert _state(data)["cursor"][1] == ""
    assert [p.name for p in (data / "dreaming").iterdir()] == [STATE_FILE]


def test_a_fact_that_runs_out_while_it_is_checked_is_not_sent(data: Path) -> None:
    fact = _ingest(data, _long("The kiln is in hall seven."))
    with _superuser(data) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            "UPDATE cairn.facts SET valid_to = %s WHERE fact_id = %s",
            (canonical_timestamp(NIGHT + timedelta(seconds=30)), fact),
        )
    # The run's start, the look before the fact, then the check's own look,
    # which is taken after its query has answered.
    times = [NIGHT, NIGHT, NIGHT + timedelta(seconds=31)]
    stub = Stub()
    (line,) = _night(
        data, stub, clock=lambda: times.pop(0) if len(times) > 1 else times[0]
    )
    assert stub.sent == [] and line["figures"]["refused"] == 1


def test_a_night_that_can_send_nothing_counts_nothing(data: Path) -> None:
    _ingest(data, _long("The kiln is in hall seven."))
    log = StringIO()
    with pytest.raises(derive.DeriveError):
        write_statements(
            _transactions(data),
            settings=_settings(),
            model="small",
            provider=lambda: Stub(),
            data=data,
            clock=lambda: NIGHT,
            stopping=threading.Event(),
            may_insert=lambda: False,
            check_lease=lambda: None,
            uuid_factory=uuid4,
            logger=configure_logging(log),
        )
    assert _state(data)["requests"] == 0


def test_a_fact_invalidated_during_the_night_is_not_sent(data: Path) -> None:
    first, second = sorted(
        _ingest(data, _long(f"Kiln {n} is in hall seven.")) for n in range(2)
    )

    class Retracting(Stub):
        def complete(self, payload: dict[str, object]) -> derive.Answer:
            _invalidate(data, second)
            return super().complete(payload)

    stub = Retracting(_statements(SAID))
    (line,) = _night(data, stub)
    assert len(stub.sent) == 1 and [row[0] for row in _derived(data)] == [first]
    assert line["figures"] | {"requests": 1, "refused": 1} == line["figures"]
    assert _state(data)["cursor"][1] == second


def test_nothing_is_sent_once_the_month_or_the_server_has_ended(data: Path) -> None:
    """The last look is after the reads and checks, which can take long:
    here midnight, and then a stop, pass during the lease check."""
    eve = datetime(2026, 12, 31, 23, 59, 50, tzinfo=NOW.tzinfo)
    _recorded(
        data,
        _ingest(data, _long("The kiln is in hall seven.")),
        eve - timedelta(days=1),
    )
    moment = [eve]
    stub = Stub()
    (line,) = _night(
        data,
        stub,
        clock=lambda: moment[0],
        check_lease=lambda: moment.__setitem__(0, eve + timedelta(seconds=20)),
    )
    assert stub.sent == [] and line["figures"]["requests"] == 0
    assert (_state(data)["requests"], _state(data)["cursor"][1]) == (0, "")
    stopping = threading.Event()
    with pytest.raises(DreamingStopped):
        _night(data, stub, now=eve, stopping=stopping, check_lease=stopping.set)
    assert stub.sent == []


def test_a_night_ends_with_its_month(data: Path) -> None:
    """No request is counted to the month before the one it was sent in."""
    eve = datetime(2026, 12, 31, 23, 59, 50, tzinfo=NOW.tzinfo)
    for n in range(2):
        _recorded(
            data,
            _ingest(data, _long(f"Kiln {n} is in hall seven.")),
            eve - timedelta(days=1),
        )
    # The run's start, then the first fact's three looks at the clock.
    times = [eve, eve, eve, eve, eve + timedelta(seconds=20)]
    stub = Stub(_statements(SAID))
    (line,) = _night(
        data, stub, clock=lambda: times.pop(0) if len(times) > 1 else times[0]
    )
    assert (line["event"], line["figures"]["requests"]) == (
        "dreaming_statements_completed",
        1,
    )
    assert (_state(data)["month"], _state(data)["requests"]) == ("2026-12", 1)
    (january,) = _night(data, stub, now=eve + timedelta(days=1), monthly_requests=1)
    assert january["figures"]["requests"] == 1


def test_a_clock_set_back_a_month_gives_no_new_allowance(data: Path) -> None:
    for n in range(2):
        _ingest(data, _long(f"Kiln {n} is in hall seven."))
    stub = Stub(_statements(SAID), _statements(SAID))
    _night(data, stub, monthly_requests=1)
    held = _state(data) | {"month": "2027-01"}
    (data / "dreaming" / STATE_FILE).write_text(json.dumps(held))
    (line,) = _night(data, stub, monthly_requests=1)
    assert line["figures"]["month_ceiling_reached"] == 1 and len(stub.sent) == 1
    assert _state(data)["month"] == "2027-01"


def test_a_state_file_this_server_did_not_write_fails_the_night(data: Path) -> None:
    _ingest(data, _long("The kiln is in hall seven."))
    directory = data / "dreaming"
    directory.mkdir()
    good: dict[str, Any] = {
        "schema": "cairn.dreaming-statements-state/v1",
        "month": "2026-12",
        "requests": 0,
        "cursor": [canonical_timestamp(NOW - timedelta(days=1)), ""],
        "stopped_on": "",
    }
    stub = Stub()
    bad = [
        "{",
        "[]",
        json.dumps({"schema": "other"}),
        *(
            json.dumps(good | changed)
            for changed in (
                {"requests": -1},
                {"requests": True},
                {"month": "2026-13"},
                {"month": "2026-1"},
                {"month": "２０２６-12"},
                {"cursor": ["２０２６-12-18T12:00:00.000000Z", ""]},
                {"cursor": ["zz", ""]},
                {"cursor": ["", ""]},
                {"cursor": [canonical_timestamp(NOW)]},
                {"stopped_on": None},
                {"extra": 1},
            )
        ),
        json.dumps({k: v for k, v in good.items() if k != "stopped_on"}),
    ]
    for text in bad:
        (directory / STATE_FILE).write_text(text)
        with pytest.raises((ValueError, CatalogueStorageError)):
            _night(data, stub)
    assert stub.sent == []
    (directory / STATE_FILE).write_text(json.dumps(good))
    _night(data, stub)
    assert len(stub.sent) == 1


def test_the_state_file_is_private(data: Path) -> None:
    _ingest(data, _long("The kiln is in hall seven."))
    _night(data, Stub(_statements(SAID)))
    directory = data / "dreaming"
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / STATE_FILE).stat().st_mode & 0o777 == 0o600
    assert [path.name for path in directory.iterdir()] == [STATE_FILE]
