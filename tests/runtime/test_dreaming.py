"""The nightly dreaming report in the server: when it runs, what it writes,
and that nothing it does reaches serving."""

from __future__ import annotations

import json
import stat
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from io import StringIO
from itertools import chain, repeat
from pathlib import Path
from typing import Any, cast

import anyio
import anyio.lowlevel
import pytest
from pydantic import ValidationError

from cairn.operations.dreaming_report import Fact
from cairn.runtime import dreaming
from cairn.runtime.config import DreamingConfig
from cairn.runtime.dreaming import (
    DreamingStopped,
    DreamingTimeout,
    next_run,
    run_dreaming_loop,
    write_report,
)
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import LogEvent, configure_logging

NOW = datetime(2026, 12, 27, 2, 0, 0, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _events(log: StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.getvalue().splitlines()]


# --- When -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("after", "at", "due"),
    [
        # Later today, and tomorrow.
        ("2026-12-27T01:59", "02:00", "2026-12-27T02:00"),
        ("2026-12-27T02:00", "02:00", "2026-12-28T02:00"),
        ("2026-12-27T02:00:00.000001", "02:00", "2026-12-28T02:00"),
        # Across the end of the year.
        ("2026-12-31T23:59", "23:58", "2027-01-01T23:58"),
        ("2026-12-31T23:59", "00:00", "2027-01-01T00:00"),
    ],
)
def test_the_next_run(after: str, at: str, due: str) -> None:
    moment = datetime.fromisoformat(after).replace(tzinfo=UTC)
    assert next_run(moment, at) == datetime.fromisoformat(due).replace(tzinfo=UTC)


def test_the_next_run_is_in_utc_whatever_zone_the_clock_gives() -> None:
    ahead = datetime(2026, 12, 28, 1, 0, tzinfo=timezone(timedelta(hours=14)))
    due = next_run(ahead, "12:00")
    assert (due, due.date()) == (
        datetime(2026, 12, 27, 12, 0, tzinfo=UTC),
        date(2026, 12, 27),
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"at": "3:00"},
        {"at": "24:00"},
        {"at": "03:00\n"},
        {"at": 180},
        {"timezone": "UTC"},
        {"report": "yes"},
        {"nightly": True},
    ],
)
def test_a_malformed_setting_is_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DreamingConfig(**fields)


def test_the_block_alone_starts_nothing() -> None:
    assert DreamingConfig().report is False


class _Clock:
    """A clock that only its own ``sleep`` moves; it ends the loop at
    ``end``."""

    def __init__(self, end: datetime) -> None:
        self.now = NOW - timedelta(hours=2)
        self.end = end
        self.longest = 0.0

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.longest = max(self.longest, seconds)
        self.now += timedelta(seconds=seconds)
        if self.now >= self.end:
            raise KeyboardInterrupt


@pytest.mark.anyio
async def test_a_failing_run_is_logged_by_class_and_the_next_night_runs() -> None:
    log = StringIO()
    clock = _Clock(NOW + timedelta(days=2, hours=1))
    ran: list[tuple[datetime, date]] = []
    outcomes: list[Exception | None] = [
        RuntimeError("a body nobody may see"),
        DreamingStopped(),
        None,
    ]

    def run(day: date) -> None:
        ran.append((clock.now, day))
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    with pytest.raises(KeyboardInterrupt):
        await run_dreaming_loop(
            DreamingConfig(report=True, at="02:00"),
            [(run, LogEvent.DREAMING_REPORT_FAILED)],
            clock=clock,
            logger=configure_logging(log),
            sleep=clock.sleep,
        )
    days = [timedelta(days=n) for n in range(3)]
    assert ran == [(NOW + day, date(2026, 12, 27) + day) for day in days]
    assert clock.longest <= dreaming.LONGEST_SLEEP_SECONDS
    (failed,) = _events(log)
    assert (failed["event"], failed["exception_type"]) == (
        "dreaming_report_failed",
        "RuntimeError",
    )
    assert "nobody" not in log.getvalue()


async def _dates(clock: _Clock, jump: Callable[[], None]) -> list[date]:
    """The dates run, with the clock moved by ``jump`` during the first."""
    ran: list[date] = []

    def run(day: date) -> None:
        ran.append(day)
        if len(ran) == 1:
            jump()

    with pytest.raises(KeyboardInterrupt):
        await run_dreaming_loop(
            DreamingConfig(report=True, at="02:00"),
            [(run, LogEvent.DREAMING_REPORT_FAILED)],
            clock=clock,
            logger=configure_logging(StringIO()),
            sleep=clock.sleep,
        )
    return ran


@pytest.mark.anyio
async def test_a_clock_set_back_during_a_run_does_not_run_the_date_again() -> None:
    clock = _Clock(NOW + timedelta(days=1, hours=1))

    def back() -> None:
        clock.now -= timedelta(minutes=5)

    assert await _dates(clock, back) == [date(2026, 12, 27), date(2026, 12, 28)]


@pytest.mark.anyio
async def test_a_clock_set_back_by_days_does_not_replace_a_report() -> None:
    clock = _Clock(NOW + timedelta(days=1, hours=1))

    def back() -> None:
        clock.now -= timedelta(days=1, hours=1)

    ran = await _dates(clock, back)
    assert ran == [date(2026, 12, 27), date(2026, 12, 26), date(2026, 12, 28)]


@pytest.mark.anyio
async def test_a_host_that_slept_runs_late_for_the_date_it_missed() -> None:
    clock = _Clock(NOW + timedelta(days=1, hours=1))
    asleep = [True]
    awake = clock.sleep

    async def sleep(seconds: float) -> None:
        if asleep and clock.now + timedelta(seconds=seconds) >= NOW:
            asleep.clear()
            clock.now = NOW + timedelta(days=1, minutes=-1)
            return
        await awake(seconds)

    clock.sleep = sleep  # type: ignore[method-assign]
    ran = await _dates(clock, lambda: None)
    assert ran == [date(2026, 12, 27), date(2026, 12, 28)]


@pytest.mark.anyio
async def test_a_clock_set_back_while_waiting_brings_the_run_forward() -> None:
    clock = _Clock(NOW + timedelta(hours=1))
    clock.now = datetime(2030, 1, 1, 12, tzinfo=UTC)
    clock.end = datetime(2031, 1, 1, tzinfo=UTC)
    awake = clock.sleep

    async def sleep(seconds: float) -> None:
        if clock.now.year == 2030:
            clock.now = NOW - timedelta(minutes=5)
            clock.end = NOW + timedelta(hours=1)
            return
        await awake(seconds)

    clock.sleep = sleep  # type: ignore[method-assign]
    assert await _dates(clock, lambda: None) == [date(2026, 12, 27)]


@pytest.mark.anyio
async def test_a_schedule_that_fails_is_logged_and_ends_the_loop_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*arguments: object) -> None:
        raise OverflowError("date value out of range")

    monkeypatch.setattr(dreaming, "next_run", missing)
    log = StringIO()
    await run_dreaming_loop(
        DreamingConfig(report=True),
        [(lambda day: None, LogEvent.DREAMING_STATEMENTS_FAILED)],
        clock=lambda: NOW,
        logger=configure_logging(log),
    )
    (failed,) = _events(log)
    assert (failed["event"], failed["exception_type"]) == (
        "dreaming_statements_failed",
        "OverflowError",
    )


@pytest.mark.anyio
async def test_a_night_s_steps_run_in_turn_and_each_fails_alone() -> None:
    log = StringIO()
    clock = _Clock(NOW + timedelta(days=1, hours=1))
    ran: list[str] = []

    def step(name: str, outcome: list[Exception | None]) -> Callable[[date], None]:
        def run(day: date) -> None:
            ran.append(f"{name} {day.day}")
            raised = outcome.pop(0)
            if raised is not None:
                raise raised

        return run

    with pytest.raises(KeyboardInterrupt):
        await run_dreaming_loop(
            DreamingConfig(report=True, at="02:00"),
            [
                (
                    step("report", [RuntimeError(), DreamingStopped()]),
                    LogEvent.DREAMING_REPORT_FAILED,
                ),
                (
                    step("statements", [LeaseError("lease_lost")]),
                    LogEvent.DREAMING_STATEMENTS_FAILED,
                ),
            ],
            clock=clock,
            logger=configure_logging(log),
            sleep=clock.sleep,
        )
    # The second night the server is stopping: the rest is left out.
    assert ran == ["report 27", "statements 27", "report 28"]
    assert [(line["event"], line["exception_type"]) for line in _events(log)] == [
        ("dreaming_report_failed", "RuntimeError"),
        ("dreaming_statements_failed", "LeaseError"),
    ]


# --- What -----------------------------------------------------------------------


@pytest.fixture
def facts(monkeypatch: pytest.MonkeyPatch) -> list[Fact]:
    """The facts ``read_facts`` gives, without a store."""
    given = [
        Fact(
            fact_id="fact-identity",
            scope=("realmname", "[]"),
            recorded_at="2026-12-26T00:00:00.000000Z",
            writer="writer-identity",
            size=500,
            body="PR 7220012 open marzipan",
            ends=False,
            has_subject=False,
            has_questions=False,
            has_statements=False,
        )
    ]

    def read(store: object, *, now: datetime, pause: Callable[[], None]) -> list[Fact]:
        pause()
        return given

    monkeypatch.setattr(dreaming, "read_facts", read)
    return given


def _write(
    data: Path,
    *,
    now: datetime = NOW,
    stopping: threading.Event | None = None,
) -> StringIO:
    log = StringIO()
    write_report(
        cast(Any, None),
        now.date(),
        data=data,
        clock=lambda: now,
        stopping=stopping or threading.Event(),
        logger=configure_logging(log),
    )
    return log


def test_a_run_writes_one_private_file_and_one_line(
    tmp_path: Path, facts: list[Fact]
) -> None:
    log = _write(tmp_path)
    path = tmp_path / "dreaming" / "report-2026-12-27.json"
    assert list(path.parent.iterdir()) == [path]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    report = json.loads(path.read_text())
    assert report["schema"] == "cairn.dreaming-report/v1"
    assert report["at"] == "2026-12-27T02:00:00.000000Z"
    assert list(report["periods"]) == ["all", "days_30", "days_7"]
    assert report["periods"]["all"]["writers"]["writer-identity"]["long"] == 1
    (line,) = _events(log)
    assert line["event"] == "dreaming_report_completed"
    figures = line["figures"]
    assert (figures["facts"], figures["long"]) == (1, 1)
    # The log names no writer, and neither place a body, scope or fact.
    assert "writer-identity" not in log.getvalue()
    for private in ("marzipan", "realmname", "fact-identity"):
        assert private not in log.getvalue() + path.read_text()


def test_the_newest_reports_are_kept_and_other_files_left(
    tmp_path: Path, facts: list[Fact]
) -> None:
    directory = tmp_path / "dreaming"
    directory.mkdir()
    (directory / "notes.txt").write_text("mine")
    # A directory by a report's name is no report.
    (directory / "report-2020-01-01.json").mkdir()
    # What a killed run leaves is replaced.
    (directory / ".report-2026-12-27.json.partial").write_text("{")
    for day in range(dreaming.KEPT_REPORTS + 5):
        _write(tmp_path, now=NOW + timedelta(days=day))
    names = sorted(path.name for path in directory.iterdir())
    assert names[0] == "notes.txt"
    assert len(names) == dreaming.KEPT_REPORTS + 2
    assert names[1:3] == ["report-2020-01-01.json", "report-2027-01-01.json"]
    # A second run on one day replaces its report.
    _write(tmp_path, now=NOW + timedelta(days=dreaming.KEPT_REPORTS + 4))
    assert len(list(directory.iterdir())) == dreaming.KEPT_REPORTS + 2


def test_a_stopping_server_ends_the_run_without_a_file(
    tmp_path: Path, facts: list[Fact]
) -> None:
    stopping = threading.Event()
    stopping.set()
    with pytest.raises(DreamingStopped):
        _write(tmp_path, stopping=stopping)
    assert list(tmp_path.iterdir()) == []


def test_a_clean_up_that_fails_leaves_the_run_completed(
    tmp_path: Path, facts: list[Fact], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dreaming, "KEPT_REPORTS", 1)
    _write(tmp_path)
    unlink = Path.unlink

    def refused(path: Path, missing_ok: bool = False) -> None:
        if path.name == "report-2026-12-27.json":
            raise PermissionError
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refused)
    (completed,) = _events(_write(tmp_path, now=NOW + timedelta(days=1)))
    assert completed["event"] == "dreaming_report_completed"
    assert len(list((tmp_path / "dreaming").iterdir())) == 2
    # The one that cannot go does not keep the others: a night later the
    # report after it is removed.
    _write(tmp_path, now=NOW + timedelta(days=2))
    assert sorted(path.name for path in (tmp_path / "dreaming").iterdir()) == [
        "report-2026-12-27.json",
        "report-2026-12-29.json",
    ]


def test_a_stop_while_the_file_is_written_leaves_none(
    tmp_path: Path, facts: list[Fact], monkeypatch: pytest.MonkeyPatch
) -> None:
    stopping = threading.Event()
    dump = json.dump

    def stopped(*arguments: Any, **options: Any) -> None:
        dump(*arguments, **options)
        stopping.set()

    monkeypatch.setattr(json, "dump", stopped)
    with pytest.raises(DreamingStopped):
        _write(tmp_path, stopping=stopping)
    assert list((tmp_path / "dreaming").iterdir()) == []


def test_a_run_that_takes_too_long_stops(
    tmp_path: Path, facts: list[Fact], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dreaming, "RUN_SECONDS", 0.0)
    with pytest.raises(DreamingTimeout):
        _write(tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("event", "figures"),
    [
        (LogEvent.RUNTIME_STARTED, {"facts": 1}),
        (LogEvent.DREAMING_REPORT_COMPLETED, {"facts": -1}),
        (LogEvent.DREAMING_REPORT_COMPLETED, {"facts": "a body"}),
        (LogEvent.DREAMING_REPORT_COMPLETED, {"facts": None}),
        (LogEvent.DREAMING_REPORT_COMPLETED, {"facts": True}),
        (LogEvent.DREAMING_REPORT_COMPLETED, {"A body": 1}),
    ],
)
def test_figures_are_refused_when_malformed_or_elsewhere(
    event: LogEvent, figures: dict[str, Any]
) -> None:
    log = StringIO()
    with pytest.raises(TypeError):
        configure_logging(log).emit(event, transport=None, figures=figures)
    assert log.getvalue() == ""


@pytest.mark.anyio
async def test_a_cancelled_loop_waits_for_the_run_in_hand() -> None:
    entered = threading.Event()
    stopping = threading.Event()
    ended: list[bool] = []
    left = anyio.Event()

    def run(day: date) -> None:
        entered.set()
        stopping.wait(10)
        ended.append(True)
        raise DreamingStopped

    # The run is due at once: the clock is a day on when it is next read.
    times = chain([NOW], repeat(NOW + timedelta(days=1)))

    async def loop(scope: anyio.CancelScope) -> None:
        with scope:
            await run_dreaming_loop(
                DreamingConfig(report=True, at="02:00"),
                [(run, LogEvent.DREAMING_REPORT_FAILED)],
                clock=lambda: next(times),
                logger=configure_logging(StringIO()),
                sleep=lambda seconds: anyio.lowlevel.checkpoint(),
            )
        left.set()

    scope = anyio.CancelScope()
    async with anyio.create_task_group() as group:
        group.start_soon(loop, scope)
        assert await anyio.to_thread.run_sync(entered.wait, 10)
        scope.cancel()
        # Cancelled, and still there while its worker is.
        await anyio.sleep(0.05)
        assert not left.is_set()
        assert ended == []
        stopping.set()
    assert ended == [True]
