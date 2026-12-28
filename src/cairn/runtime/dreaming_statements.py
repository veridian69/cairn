"""Statements for new long facts, written by the serving process.

A step of the nightly dreaming run, there only with a ``dreaming.statements``
block. It is ``cairn derive-descriptors --recipe statements/v1`` for the facts
recorded since the last night, with the server running: the same request, the
same reading and screening of the answer, the same row and audit event
(``operations.derive_descriptors.derive``). Each fact it writes is queued for
the index in the same transaction, so that delivery embeds its statements.

This is the one place the serving process sends memory text to a model for
generation. What bounds it is the operator's block: the provider's host named
again, the most requests a night, and the most a calendar month (UTC). It
sends a fact's body alone, never a ``restricted`` fact, and logs counts and
closed codes only.

Which facts: those of the realm recorded after a cursor, oldest first, long
enough for the recipe, live, without statements. A fact that is not valid
yet on its night is passed over like a refused one. The cursor starts
``START_DAYS`` back and moves past every fact that has its outcome, a refused
answer included: the server asks about a fact once, and what it leaves
behind is for the offline command. A provider failure that stops the run
leaves the cursor before the fact it failed on; the second night running that
a request for the same fact fails, the cursor passes it, since a provider
can refuse one fact for ever (its length, a content filter).

The cursor orders facts by ``recorded_at``, which a writer takes before it
commits. A fact committed more than ``SETTLE_SECONDS`` after its own time,
behind a later fact that a run has settled, is never asked about: it is left
to the offline command like a refused one.

The cursor and the month's count are a small file beside the reports. It is
written before anything is sent, with the night's whole allowance counted,
and corrected when the step ends, however it ends: a process that dies in
between, or loses the lease, has counted too many. Too few are counted only
if a successor's count is replaced between this server's look at the lease
and the file taking its name. A night ends at the end of
its month, so that no request is counted to the month before. Without the
file the count starts again and the cursor goes back to ``START_DAYS``; a
file that cannot be read fails the run until an operator removes it.
"""

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final, cast
from uuid import UUID

from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.operations.derive_descriptors import (
    STATEMENTS_V1,
    Provider,
    Report,
    derive,
)
from cairn.runtime.config import DreamingStatementsConfig
from cairn.runtime.dreaming import DIRECTORY, DreamingStopped, store_private
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import LogEvent, SafeLogger

SCHEMA: Final = "cairn.dreaming-statements-state/v1"
STATE_FILE: Final = "statements-state.json"
START_DAYS: Final = 7
# A fact this new waits for the next night: one still being committed with
# an earlier time than the cursor's would never be asked about.
SETTLE_SECONDS: Final = 900
# For one request. A stopping server waits this long at most for the one in
# hand.
TIMEOUT_SECONDS: Final = 30.0


_MONTH: Final = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")


@dataclass(frozen=True, slots=True)
class State:
    """The month counted, the requests sent in it, the last fact that has
    its outcome, as ``recorded_at`` and fact ID, and the fact whose request
    stopped the last night, if one did."""

    month: str
    requests: int
    cursor: tuple[str, str]
    stopped_on: str


def _read_state(path: Path, month: str, start: str) -> State:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return State(month, 0, (start, ""), "")
    held = json.loads(raw)
    if (
        type(held) is not dict
        or set(held) != {"schema", "month", "requests", "cursor", "stopped_on"}
        or held["schema"] != SCHEMA
        or type(held["month"]) is not str
        or _MONTH.fullmatch(held["month"]) is None
        or type(held["requests"]) is not int
        or held["requests"] < 0
        or type(held["cursor"]) is not list
        or len(held["cursor"]) != 2
        or not all(type(part) is str for part in held["cursor"])
        or type(held["stopped_on"]) is not str
    ):
        raise ValueError("the statements state file is not one this server wrote")
    # The canonical form, and in ASCII: the cursor and the month are compared
    # as text.
    if not held["cursor"][0].isascii():
        raise ValueError("the statements state file is not one this server wrote")
    parse_timestamp(held["cursor"][0])
    # A count for a later month than the clock's stays: the clock was set
    # back, and that is no new allowance.
    requests = held["requests"] if held["month"] >= month else 0
    return State(
        max(month, held["month"]),
        requests,
        (held["cursor"][0], held["cursor"][1]),
        held["stopped_on"],
    )


def _write_state(
    directory: Path, state: State, before_naming: Callable[[], None] = lambda: None
) -> None:
    store_private(
        directory,
        STATE_FILE,
        {
            "schema": SCHEMA,
            "month": state.month,
            "requests": state.requests,
            "cursor": list(state.cursor),
            "stopped_on": state.stopped_on,
        },
        before_naming,
    )


def candidates(
    transactions: CatalogueTransactions,
    *,
    realm: str,
    cursor: tuple[str, str],
    now: datetime,
    limit: int,
) -> list[tuple[str, str, int, str]]:
    """The next facts to ask about, oldest first: fact ID, classification,
    body size and ``recorded_at``."""
    at = canonical_timestamp(now)
    with transactions.store.read() as connection:
        rows = connection.execute(
            "SELECT f.fact_id, f.classification, octet_length(f.body), f.recorded_at "
            "FROM facts f WHERE f.realm_id = ? "
            "AND f.classification IN ('public', 'internal') "
            "AND (f.recorded_at > ? OR (f.recorded_at = ? AND f.fact_id > ?)) "
            "AND f.recorded_at <= ? AND ? <= CAST(octet_length(f.body) AS bigint) "
            "AND (f.valid_from IS NULL OR f.valid_from <= ?) "
            "AND (f.valid_to IS NULL OR f.valid_to > ?) "
            "AND NOT EXISTS (SELECT 1 FROM fact_derived_descriptors x "
            "WHERE x.fact_id = f.fact_id AND x.recipe = ?) "
            "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
            "WHERE i.fact_id = f.fact_id) "
            "ORDER BY f.recorded_at, f.fact_id LIMIT ?",
            (
                realm,
                cursor[0],
                cursor[0],
                cursor[1],
                canonical_timestamp(now - timedelta(seconds=SETTLE_SECONDS)),
                STATEMENTS_V1.min_body_bytes,
                at,
                at,
                STATEMENTS_V1.name,
                limit,
            ),
        ).fetchall()
    return [(str(r[0]), str(r[1]), cast(int, r[2]), str(r[3])) for r in rows]


def still_live(
    transactions: CatalogueTransactions, fact_id: str, clock: Callable[[], datetime]
) -> bool:
    """Whether the fact may still be sent: it is a candidate chosen minutes
    ago, and a writer may have invalidated it since, or its validity ended.
    The validity is judged by the clock once the answer is here: the read can
    wait, and so can its query."""
    with transactions.store.read() as connection:
        rows = connection.execute(
            "SELECT f.valid_from, f.valid_to FROM facts f WHERE f.fact_id = ? "
            "AND f.classification IN ('public', 'internal') "
            "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
            "WHERE i.fact_id = f.fact_id)",
            (fact_id,),
        ).fetchall()
    if len(rows) != 1:
        return False
    at = canonical_timestamp(clock())
    valid_from, valid_to = rows[0]
    return (valid_from is None or str(valid_from) <= at) and (
        valid_to is None or str(valid_to) > at
    )


class _Ending:
    """``derive``'s reason to stop before the next fact: the server is
    stopping, or the month that counts this night's requests is over."""

    def __init__(
        self, stopping: threading.Event, clock: Callable[[], datetime], month: str
    ) -> None:
        self._stopping = stopping
        self._clock = clock
        self._month = month

    def is_set(self) -> bool:
        return self._stopping.is_set() or self._clock().strftime("%Y-%m") > self._month


def write_statements(
    transactions: CatalogueTransactions,
    *,
    settings: DreamingStatementsConfig,
    model: str,
    provider: Callable[[], Provider],
    data: Path,
    clock: Callable[[], datetime],
    stopping: threading.Event,
    may_insert: Callable[[], bool],
    check_lease: Callable[[], None],
    uuid_factory: Callable[[], UUID],
    logger: SafeLogger,
) -> None:
    """One night's step. ``provider`` opens the configured provider; it is
    closed here. ``may_insert`` and ``check_lease`` are ``derive``'s."""
    now = clock()
    directory = data / DIRECTORY
    state = _read_state(
        directory / STATE_FILE,
        now.strftime("%Y-%m"),
        canonical_timestamp(now - timedelta(days=START_DAYS)),
    )
    allowance = min(
        settings.nightly_requests, settings.monthly_requests - state.requests
    )
    chosen = (
        candidates(
            transactions,
            realm=settings.realm,
            cursor=state.cursor,
            now=now,
            limit=allowance,
        )
        if allowance > 0
        else []
    )
    figures = {
        "candidates": len(chosen),
        "requests": 0,
        "described": 0,
        "refused": 0,
        "month_requests": state.requests,
        "month_ceiling_reached": int(allowance <= 0),
    }
    if stopping.is_set():
        raise DreamingStopped
    if not chosen:
        logger.emit(
            LogEvent.DREAMING_STATEMENTS_COMPLETED, transport=None, figures=figures
        )
        return
    opened = provider()
    report = Report()
    after = state
    lost: Exception | None = None
    try:
        _write_state(
            directory,
            State(
                state.month,
                state.requests + len(chosen),
                state.cursor,
                state.stopped_on,
            ),
            # As at the end: not by a server that has lost the lease.
            check_lease,
        )
        derive(
            transactions,
            opened,
            realm=settings.realm,
            principal=UUID(settings.principal),
            recipe=STATEMENTS_V1,
            model=model,
            limit=None,
            max_requests=len(chosen),
            include_restricted=False,
            dry_run=False,
            uuid_factory=uuid_factory,
            may_insert=may_insert,
            interrupted=_Ending(stopping, clock, state.month),
            check_lease=check_lease,
            candidates=[row[:3] for row in chosen],
            project={row[0]: row[3] for row in chosen},
            live=lambda fact_id: still_live(transactions, fact_id, clock),
            report=report,
        )
    finally:
        close = getattr(opened, "close", None)
        if callable(close):
            close()
        after = _progress(state, chosen, report)
        # Not by a server that has lost the lease: its successor may have
        # written the file since. The lease is asked about last of all, with
        # the file ready, and a loss leaves the old file: the night's whole
        # allowance then stays counted, which errs towards sending less.
        try:
            _write_state(directory, after, check_lease)
        except LeaseError as error:
            lost = error
    if lost is not None:
        # Found only here: the night did not complete as its figures would
        # say, and the server is on its way out.
        raise lost
    if stopping.is_set():
        raise DreamingStopped
    figures |= {
        "requests": report.requests,
        "described": report.described,
        "refused": sum(report.refused.values()),
        "month_requests": after.requests,
    }
    if report.stopped in (None, "interrupted"):
        # Interrupted and not stopping: the month ended during the night.
        logger.emit(
            LogEvent.DREAMING_STATEMENTS_COMPLETED, transport=None, figures=figures
        )
    else:
        # A provider failure, by its closed code.
        logger.emit(
            LogEvent.DREAMING_STATEMENTS_FAILED,
            level=logging.WARNING,
            transport=None,
            adapter_code=report.stopped,
            figures=figures,
        )


def _progress(
    state: State, chosen: list[tuple[str, str, int, str]], report: Report
) -> State:
    """The state after a pass that got as far as ``report`` says."""
    settled = report.settled
    stopped_on = ""
    failed = report.stopped not in (None, "interrupted") and settled < len(chosen)
    # Only a request that left the server says anything about its fact: a
    # provider that cannot be reached fails whatever is asked.
    if failed and report.requests == report.calls:
        if state.stopped_on == chosen[settled][0]:
            settled += 1
        else:
            stopped_on = chosen[settled][0]
    last = chosen[settled - 1] if settled else None
    return State(
        state.month,
        state.requests + report.requests,
        (last[3], last[0]) if last is not None else state.cursor,
        stopped_on,
    )
