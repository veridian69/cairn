"""The dreaming report: what could be tidied in a store, counted and not
acted on.

``count`` is a function of the facts alone. ``read_facts`` reads them
through the serving store, a page to a transaction. Neither writes, and
neither calls a provider. A report holds counts and principal identifiers:
no body, subject, scope or fact identifier.

Progress groups and possibly outdated facts are candidates by a word rule,
which reads English status words only. They are not findings.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, cast

from cairn.authority import lexical
from cairn.authority.recall_pipeline import (
    JACCARD_DENOMINATOR,
    JACCARD_NUMERATOR,
    _near_duplicate,
    _polarity,
    _reference,
)
from cairn.catalogue.descriptors import MIN_STATEMENT_BODY_BYTES, parse_stored
from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.timestamps import canonical_timestamp

PERIOD_DAYS: Final = (30, 7)
# A progress group has at least this many live facts.
MIN_GROUP: Final = 3
# How far into a body a status word counts, in characters.
STATUS_CHARACTERS: Final = 400
PAGE_ROWS: Final = 100
# The most fact text one run compares; the page that crosses the limit is
# read before it is refused. Ordinary text takes far less, but comparing
# hostile text can take some fifty times its size in memory, so up to about
# 1 GiB, and nothing else bounds what writers store.
MAX_BODY_BYTES: Final = 16 * 1024 * 1024
# Facts handled between two calls of ``pause``.
BATCH: Final = 10

_STATEMENTS: Final = "statements/v1"
_NUMBERED: Final = re.compile(
    r"(?:\b(?:pr|pull request|issue)\s*(?:#\s*)?|#)(\d+)\b(?!\.\d)", re.IGNORECASE
)
_STATUS: Final = re.compile(
    r"\b(?:open|next|done|progress|merged|waits?|waiting|pending|not yet"
    r"|remaining|in work|handoff|as of)\b",
    re.IGNORECASE,
)


class DreamingTooLarge(Exception):
    """The live facts hold more than ``MAX_BODY_BYTES`` of text."""


@dataclass(frozen=True, slots=True)
class Fact:
    """A live fact as the report reads it. ``scope`` is the realm and the
    stored scope segments. ``body`` is None when it is not valid UTF-8."""

    fact_id: str
    scope: tuple[str, str]
    recorded_at: str
    writer: str
    size: int
    body: str | None
    ends: bool
    has_subject: bool
    has_questions: bool
    has_statements: bool


@dataclass(frozen=True, slots=True)
class WriterCounts:
    facts: int
    long: int
    without_subject: int
    without_questions: int


@dataclass(frozen=True, slots=True)
class Counts:
    """One period's figures. A fact belongs to a period by when it was
    recorded; what it is compared with is every live fact of its scope."""

    facts: int
    unreadable: int
    long: int
    long_without_statements: int
    # Facts with an earlier near duplicate: by the same writer, which recall
    # folds, or else by another one only, which it does not.
    duplicates_same_writer: int
    duplicates_other_writer: int
    progress_groups: int
    progress_facts: int
    largest_progress_group: int
    possibly_outdated: int
    writers: dict[str, WriterCounts]


def _nothing() -> None:
    return None


def count(
    facts: Iterable[Fact], *, now: datetime, pause: Callable[[], None] = _nothing
) -> dict[str, Counts]:
    """The figures for ``all`` and for the last 30 and 7 days. ``pause`` is
    called after every ``BATCH`` facts of each step; it may sleep, or raise
    to stop the run."""
    ordered = sorted(facts, key=lambda fact: (fact.recorded_at, fact.fact_id))
    duplicates = _duplicates(ordered, pause)
    groups = _progress_groups(ordered, pause)
    result = {"all": _period(ordered, "", duplicates, groups)}
    for days in PERIOD_DAYS:
        since = canonical_timestamp(now - timedelta(days=days))
        result[f"days_{days}"] = _period(ordered, since, duplicates, groups)
    return result


def _period(
    facts: Sequence[Fact],
    since: str,
    duplicates: dict[str, bool],
    groups: Sequence[Sequence[Fact]],
) -> Counts:
    # Stored timestamps are canonical, so their text sorts as time does.
    chosen = [fact for fact in facts if fact.recorded_at >= since]
    long = [fact for fact in chosen if fact.size >= MIN_STATEMENT_BODY_BYTES]
    found = [duplicates[f.fact_id] for f in chosen if f.fact_id in duplicates]
    members = [[f for f in group if f.recorded_at >= since] for group in groups]
    touched = [
        (group, recent) for group, recent in zip(groups, members, strict=True) if recent
    ]
    by_writer: dict[str, list[Fact]] = defaultdict(list)
    for fact in chosen:
        by_writer[fact.writer].append(fact)
    return Counts(
        facts=len(chosen),
        unreadable=sum(fact.body is None for fact in chosen),
        long=len(long),
        long_without_statements=sum(not fact.has_statements for fact in long),
        duplicates_same_writer=sum(found),
        duplicates_other_writer=len(found) - sum(found),
        progress_groups=len(touched),
        progress_facts=sum(len(recent) for _, recent in touched),
        largest_progress_group=max((len(group) for group, _ in touched), default=0),
        possibly_outdated=sum(
            fact is not group[-1] and not fact.ends
            for group, recent in touched
            for fact in recent
        ),
        writers={
            writer: WriterCounts(
                facts=len(own),
                long=sum(f.size >= MIN_STATEMENT_BODY_BYTES for f in own),
                without_subject=sum(not f.has_subject for f in own),
                without_questions=sum(not f.has_questions for f in own),
            )
            for writer, own in sorted(by_writer.items())
        },
    )


def _duplicates(facts: Sequence[Fact], pause: Callable[[], None]) -> dict[str, bool]:
    """Each fact with an earlier near duplicate in its scope, by recall's
    rule, and whether one of those has the same writer.

    Two sets that share nine tenths of their union share a token among the
    rarest tenth of each, whatever fixed order "rarest" follows, so only
    facts that do are compared. Bodies are read past recall's profile cache:
    a pass over the whole store would empty it."""
    read: list[tuple[Fact, frozenset[str], frozenset[str]]] = []
    frequency: Counter[str] = Counter()
    for position, fact in enumerate(facts, 1):
        if fact.body is not None:
            tokens = frozenset(lexical.counts(fact.body))
            frequency.update(tokens)
            read.append((fact, tokens, _polarity(fact.body)))
        if position % BATCH == 0:
            pause()
    found: dict[str, bool] = {}
    earlier: dict[tuple[tuple[str, str], str], list[int]] = defaultdict(list)
    for position, (fact, tokens, polarity) in enumerate(read):
        needed = -(-JACCARD_NUMERATOR * len(tokens) // JACCARD_DENOMINATOR)
        rarest = sorted(tokens, key=lambda token: (frequency[token], token))
        # A body without tokens is a duplicate only of an equal one.
        keys = rarest[: len(tokens) - needed + 1] or ["\0" + cast(str, fact.body)]
        candidates = {at for key in keys for at in earlier[(fact.scope, key)]}
        writers = {
            read[at][0].writer
            for at in candidates
            if _near_duplicate(
                tokens,
                read[at][1],
                cast(str, fact.body),
                cast(str, read[at][0].body),
                polarity,
                read[at][2],
            )
        }
        if writers:
            found[fact.fact_id] = fact.writer in writers
        for key in keys:
            earlier[(fact.scope, key)].append(position)
        if position % BATCH == BATCH - 1:
            pause()
    return found


def _progress_groups(
    facts: Sequence[Fact], pause: Callable[[], None]
) -> list[list[Fact]]:
    """Facts of one scope with a status word near their start that name the
    same issue or PR number first, oldest first, ``MIN_GROUP`` or more."""
    groups: dict[tuple[tuple[str, str], str], list[Fact]] = defaultdict(list)
    for position, fact in enumerate(facts, 1):
        if fact.body is not None:
            number = _NUMBERED.search(fact.body)
            if number and _STATUS.search(fact.body[:STATUS_CHARACTERS]):
                groups[(fact.scope, _reference(number[1]))].append(fact)
        if position % BATCH == 0:
            pause()
    return [group for group in groups.values() if len(group) >= MIN_GROUP]


def read_facts(
    store: CatalogueStore, *, now: datetime, pause: Callable[[], None] = _nothing
) -> list[Fact]:
    """Every fact live at ``now``, a page to a read transaction, so that no
    transaction lasts as long as the run. Which facts are live is settled as
    of ``now``: one invalidated since is still read. Statements derived since
    may already show."""
    at = canonical_timestamp(now)
    facts: list[Fact] = []
    held = 0
    after = ""
    while True:
        with store.read() as connection:
            rows = connection.execute(
                "SELECT f.fact_id, f.realm_id, f.scope_segments, f.recorded_at, "
                "f.promoted_by, a.principal_id, cairn.octets(f.body), f.valid_to, "
                "cairn.octets(d.descriptor), "
                "EXISTS (SELECT 1 FROM fact_derived_descriptors x "
                "WHERE x.fact_id = f.fact_id AND x.recipe = ?) "
                "FROM facts f "
                "LEFT JOIN assertions a ON a.assertion_id = f.assertion_id "
                "LEFT JOIN fact_descriptors d ON d.fact_id = f.fact_id "
                "WHERE f.fact_id > ? AND f.recorded_at <= ? "
                "AND (f.valid_from IS NULL OR f.valid_from <= ?) "
                "AND (f.valid_to IS NULL OR f.valid_to > ?) "
                "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
                "WHERE i.fact_id = f.fact_id AND i.invalidated_at <= ?) "
                "ORDER BY f.fact_id LIMIT ?",
                (_STATEMENTS, after, at, at, at, at, PAGE_ROWS),
            ).fetchall()
        page = [_fact(row) for row in rows]
        held += sum(fact.size for fact in page)
        if held > MAX_BODY_BYTES:
            raise DreamingTooLarge
        facts.extend(page)
        if len(rows) < PAGE_ROWS:
            return facts
        after = cast(str, rows[-1][0])
        pause()


def _fact(row: Sequence[object]) -> Fact:
    octets = bytes(cast(bytes, row[6]))
    try:
        body = octets.decode("utf-8")
    except UnicodeDecodeError:
        body = None
    described = parse_stored(row[8]) or (None, (), ())
    return Fact(
        fact_id=cast(str, row[0]),
        scope=(cast(str, row[1]), cast(str, row[2])),
        recorded_at=cast(str, row[3]),
        # A fact has an assertion or, when it was promoted, a promoter.
        writer=cast(str, row[4] or row[5]),
        size=len(octets),
        body=body,
        ends=row[7] is not None,
        has_subject=described[0] is not None,
        has_questions=bool(described[1]),
        has_statements=bool(row[9]),
    )
