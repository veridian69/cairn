"""The nightly dreaming run in the serving process, and its report.

One task beside the delivery loop, started only when a step is asked for.
Once a day it runs its steps in turn: the report here, if
``dreaming.report`` is on, and statements for new long facts
(``runtime.dreaming_statements``).

The report counts what could be tidied (``operations.dreaming_report``),
writes the figures to a file under ``paths.data`` and logs one line. It
changes nothing in the store and calls no provider. The files are no custody:
nothing reads them back, a backup leaves them out, and losing them loses
nothing.

A run works on a worker thread and rests between batches, so that requests go
first. It ends early when the server stops or the run passes ``RUN_SECONDS``.
Whatever a run raises is logged by class name alone, and the next night tries
again: a report never affects serving or readiness.
"""

import contextlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

import anyio

from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.operations.dreaming_report import Counts, count, read_facts
from cairn.runtime.config import DreamingConfig
from cairn.runtime.logging import LogEvent, SafeLogger

SCHEMA: Final = "cairn.dreaming-report/v1"
DIRECTORY: Final = "dreaming"
KEPT_REPORTS: Final = 30
RUN_SECONDS: Final = 300.0
REST_SECONDS: Final = 0.01
# The longest sleep before the clock is read again, so that a clock that was
# set, or a host that slept, moves a run by no more than this.
LONGEST_SLEEP_SECONDS: Final = 600.0

_REPORT_NAME: Final = re.compile(r"report-\d{4}-\d{2}-\d{2}\.json")


class DreamingStopped(Exception):
    """The server is stopping: the run ends without a report or a log line."""


class DreamingTimeout(Exception):
    """The run passed ``RUN_SECONDS``."""


def next_run(after: datetime, at: str) -> datetime:
    """The first moment after ``after`` at which it is ``at`` in UTC. A local
    time would skip, repeat and move runs with every change of clocks."""
    hour, minute = (int(part) for part in at.split(":"))
    due = after.astimezone(UTC).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    return due if due > after else due + timedelta(days=1)


async def run_dreaming_loop(
    config: DreamingConfig,
    steps: Sequence[tuple[Callable[[date], None], LogEvent]],
    *,
    clock: Callable[[], datetime],
    logger: SafeLogger,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> None:
    """Call each of ``steps`` in turn on a worker thread at each due time,
    with the UTC date it was due on. A step comes with the event that logs
    its failure, by class name alone, and one step's failure leaves the next
    to run. A cancellation waits for a step in hand: a step stops itself once
    the server is stopping, and the rest of that night is left out. A server
    that was down at the hour
    does not catch up; one whose host slept through it runs late, for the
    date it missed.

    No date runs twice in the life of the loop, whatever the clock does, and
    a clock that is set back while the loop waits brings the next run forward
    with it. Should the schedule itself fail, that is logged and the loop
    ends: nothing more runs until a restart, and the server serves on."""
    ran: set[date] = set()

    def failed(event: LogEvent, error: Exception) -> None:
        logger.emit(
            event,
            level=logging.WARNING,
            transport=None,
            exception_type=type(error).__name__,
        )

    def upcoming(now: datetime) -> datetime:
        due = next_run(now, config.at)
        while due.date() in ran:
            due = next_run(due, config.at)
        return due

    while True:
        try:
            now = clock()
            due = upcoming(now)
            while now < due:
                left = (due - now).total_seconds()
                await sleep(min(left, LONGEST_SLEEP_SECONDS))
                now = clock()
                if now < due:
                    due = upcoming(now)
        except Exception as error:
            failed(steps[0][1], error)
            return
        day = due.date()
        ran.add(day)
        for step, failure in steps:
            try:
                await anyio.to_thread.run_sync(step, day)
            except DreamingStopped:
                break
            except Exception as error:
                failed(failure, error)


def write_report(
    store: CatalogueStore,
    day: date,
    *,
    data: Path,
    clock: Callable[[], datetime],
    stopping: threading.Event,
    logger: SafeLogger,
) -> None:
    """The run for ``day``: read, count, write the file, log the line. A stop
    or the time limit ends it until the file takes its name. From then on the
    report exists, so it is logged as completed, with the time it all took;
    the file's own ``duration_ms`` ends where its writing begins."""
    started = time.monotonic()

    def pause() -> None:
        if stopping.wait(REST_SECONDS):
            raise DreamingStopped
        if time.monotonic() - started > RUN_SECONDS:
            raise DreamingTimeout

    def elapsed_ms() -> float:
        return round((time.monotonic() - started) * 1000, 1)

    now = clock()
    pause()
    periods = count(read_facts(store, now=now, pause=pause), now=now, pause=pause)
    pause()
    counted_ms = elapsed_ms()
    _store_file(
        data / DIRECTORY,
        f"report-{day.isoformat()}.json",
        {
            "schema": SCHEMA,
            "at": canonical_timestamp(now),
            "duration_ms": counted_ms,
            "periods": {name: asdict(counts) for name, counts in periods.items()},
        },
        pause,
    )
    logger.emit(
        LogEvent.DREAMING_REPORT_COMPLETED,
        transport=None,
        duration_ms=elapsed_ms(),
        figures=_figures(periods["all"]),
    )


def _figures(counts: Counts) -> dict[str, int]:
    """The counts themselves: every field but the writers."""
    return {name: value for name, value in asdict(counts).items() if type(value) is int}


def store_private(
    directory: Path,
    name: str,
    content: dict[str, object],
    before_naming: Callable[[], None] = lambda: None,
) -> None:
    """``content`` as the file ``name``: the whole file or none of it,
    readable by the server's user only. ``before_naming`` may raise to leave
    no file."""
    directory.mkdir(mode=0o700, exist_ok=True)
    partial = directory / f".{name}.partial"
    partial.unlink(missing_ok=True)
    handle = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(content, file, indent=1, sort_keys=True)
            file.write("\n")
        before_naming()
        partial.replace(directory / name)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _store_file(
    directory: Path,
    name: str,
    report: dict[str, object],
    pause: Callable[[], None],
) -> None:
    """The report, and then only the newest ``KEPT_REPORTS``. No other file
    is touched. ``pause`` has its last say before the file takes its name."""
    store_private(directory, name, report, pause)
    # The report is in place: what cannot be removed waits for a later night,
    # and does not keep the others.
    reports: list[Path] = []
    with contextlib.suppress(OSError):
        reports = sorted(
            path
            for path in directory.iterdir()
            if _REPORT_NAME.fullmatch(path.name) and path.is_file()
        )
    for old in reports[:-KEPT_REPORTS]:
        with contextlib.suppress(OSError):
            old.unlink(missing_ok=True)
