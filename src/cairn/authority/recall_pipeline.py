"""Recall's pipeline frame: a pure ranking of admitted facts.

Every result is a function of the arguments. There is no catalogue, index,
transport or clock, so every statistic (BM25's N, df and average length) and
every rank is computed over exactly the facts the caller passes in. The
caller must pass the request's allowed set and nothing else: facts the
caller may read, admitted and trust-filtered. Then no fact outside that set
can move a score or an order.

The one piece of state is the body profile cache (``profile``). It is keyed
by a namespace and a text (a body, a fact's descriptor text or one of its
descriptor identifiers, each read the same way), and holds only what that
text determines:
its content-token counts and length, its raw words and its identifier keys.
A hit returns exactly what a miss computes, so the cache can change no
output; it holds no population statistic, so nothing about one caller's
facts can reach another's result; and a caller can obtain an entry only by
already holding its text. Bound and eviction are those of lexical's body
cache.

The steps:

1. Query reading: the caller's intent hint, else fixed English rules.
2. Candidate lists, each keeping ranks up to ``LIST_DEPTH`` (facts sharing
   a rank kept together): identifiers (the body's keys and those of the
   fact's descriptor identifiers), body words
   (BM25 with vectors present, main's content-token count without), and
   body vectors (grade rank; ungraded members share the next rank). On the
   fused/v2 path a described fact's words document is its body and its
   descriptor text (``Candidate.descriptor_text``: subjects and questions)
   together, with BM25's N, df and average length over every allowed
   fact; an undescribed fact's is its body alone, as before. A
   descriptor-words list (BM25 over the descriptor texts alone) then names
   the facts whose descriptors share a content token with the query; it
   orders nothing and confers no relevance of its own (on this path a
   rare query content token in the joined words document does).
3. Fusion, in integer arithmetic. When the staged PostgreSQL source
   answered (``VectorEvidence.pooled`` is a mapping, possibly empty;
   fused/v2): a convex combination of each list's score over its best
   (identifier keys shared, BM25, and the pooled whole-body grade above
   the floor, the lowest retained of the ``LIST_DEPTH`` best pooled grades
   the caller may read), weighted ``W_IDENTIFIERS``, ``W_WORDS`` and
   ``W_VECTORS``; clause grades then only confer membership. When the
   source says so (``VectorEvidence.raised``) the request's
   ``STATEMENT_DEPTH`` best pooled grades, shared equally among its
   partitions, were raised part-way to the fact's best
   statement (``raised_grade``) before the cut; ranking reads them as any
   other and only names the rule. Otherwise
   (fused/v1: no source, degraded, members only, or any other source):
   reciprocal rank fusion, k 60, equal weights. In ``lookup``, facts in
   the identifier list form a first tier.
4. Set selection: near duplicates by the same writer folded, at most three
   hits per subject in the first ten (the rest moved after the tenth), and
   in ``history`` the predecessors of the first three hits placed after them.
5. Displayed scores that never rise down the list (``_displayed``).

Order is decided by integers only: BM25 and grades are quantised before
they are compared, fused scores are exact integers or integer quotients, and ties fall
to the newest fact, then the fact id. Permuting the input never changes the
output.
"""

import math
import re
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, KeysView, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from sys import getsizeof
from threading import Lock
from types import MappingProxyType
from typing import Literal, cast
from uuid import UUID

from cairn.authority import lexical
from cairn.projection.semantic_evidence import STATEMENT_DEPTH

Intent = Literal["current", "history", "lookup"]
INTENTS: frozenset[str] = frozenset({"current", "history", "lookup"})

# Fixed parameters of the ranking; every result depends on them.
# Reciprocal rank fusion orders the words-only path (fused/v1).
RRF_K = 60
# Convex fusion with pooled grades (fused/v2): each list's score over its
# best, weighted. Measured on 18 December 2026 with recorded BGE-M3 vectors
# on a synthetic corpus and a private store copy; the rule was fixed before
# measuring. Among words to vectors 2:3, 1:1, 3:2, 2:1 and 3:1, tuned on the
# synthetic development split and the store's 29 trial questions: no shape
# may lose recall@10 or delivered against fused/v1 by more than one query,
# and of those passing (1:1, 3:2) the highest mean MRR over question and
# statement shapes wins (3:2 0.4501, 1:1 0.4499, fused/v1 0.3913). 2:3 had
# the highest MRR (0.4829) but lost two delivered trial questions.
W_WORDS = 3
W_VECTORS = 2
# Shared identifier keys outside the lookup tier: 0 against 3 (the words
# weight), on the synthetic development split only: 0 was as good or
# better on every shape (question MRR 0.5305 against 0.5259, statement
# 0.5237 against 0.5099, lookup and history equal). At 0 the identifier
# list still forms the lookup tier and confers relevance; it adds no score.
W_IDENTIFIERS = 0
K1 = 1.2
# Length normalisation. 0.4 since v3.6 (0.75 before): measured on 25 December
# 2026 on real recall queries against a store copy, graded blind, the rule
# fixed before measuring. On 132 fresh queries with a stored answer the right
# fact came first for 86 against 83 and nDCG@10 rose by 0.015 (95 % interval
# 0.003 to 0.027). Long notes that answer a query lost too much at 0.75. On
# the synthetic corpus no shape moved recall@10 by more than one query.
B = 0.4
LIST_DEPTH = 256
LOOKUP_MAX_TOKENS = 6
JACCARD_NUMERATOR, JACCARD_DENOMINATOR = 9, 10
# Words that state or qualify a claim: negation, affirmation and modality.
# Two facts fold only when their bodies hold the same of these. Content
# tokens cannot see them: most are stop words, and the rest can differ
# inside the nine-tenths overlap of a long body.
POLARITY_WORDS = frozenset(
    "not no nor never none nothing nobody nowhere neither without except yes "
    "can could will would shall should may might must".split()
)
# A contraction reads as its expansion: "don't" is "do not", "can't" and
# "cannot" are "can not", "won't" is "will not" and "shan't" "shall not".
_CONTRACTED_NOT = re.compile(r"(?<![^\W_])([^\W_]*)n['\u2019]t(?![^\W_])")
_POLARITY_WORD = re.compile(r"[^\W_]+")
_CONTRACTED_STEMS = MappingProxyType({"ca": "can", "wo": "will", "sha": "shall"})
SELECTION_DEPTH = 64
SUBJECT_WINDOW = 10
SUBJECT_CAP = 3
# False: a fact past the subject cap is moved to just after the subject
# window, so nothing eligible disappears. True: it is not returned.
SUBJECT_CAP_DROPS = False
HISTORY_PREDECESSOR_HITS = 3
# The body profile cache's namespace when the caller names none.
SHARED_CACHE_NAMESPACE = ""
# The body-words order when no vector list exists: "count" is the
# distinct content-token count of the earlier lexical-age ranking; "bm25"
# is BM25.
WORDS_ONLY_ORDER: Literal["count", "bm25"] = "count"
# A compound with more parts than this yields no sub-runs, which keeps the
# body side linear in the text however long a compound is.
MAX_SPLIT_PARTS = 12

IDENTIFIERS = "identifiers"
BODY_WORDS = "body words"
DESCRIPTOR_WORDS = "descriptor words"
BODY_VECTORS = "body vectors"
LIST_ORDER = (IDENTIFIERS, BODY_WORDS, DESCRIPTOR_WORDS, BODY_VECTORS)

_BM25_SCALE = 1_000_000_000
_GRADE_SCALE = 1_000_000
UNIT_SCALE = 1_000_000
# In a lookup, first-tier scores lie in [TIER_FLOOR, UNIT_SCALE] and the
# rest in [0, TIER_FLOOR].
TIER_FLOOR = UNIT_SCALE // 2
# On the fused/v2 path a shared query content token makes a fact relevant
# only when it is rare: held by at most RARE_TOKEN_PERCENT of the request's
# allowed facts, or by at most RARE_TOKEN_FLOOR of them, whichever is more,
# so a small scope keeps every content token (on the private
# trial store this cut median eligibility for unanswerable queries from
# 2,515 to 545 and lost no labelled answer; the floor lies below 20 percent
# of both measured corpora, so it changes none of those results).
RARE_TOKEN_PERCENT = 20
RARE_TOKEN_FLOOR = 50


@dataclass(frozen=True, slots=True)
class Candidate:
    """One fact of the request's allowed set. ``identifiers`` are the
    identifiers its descriptors give; ``descriptor_text`` is its
    descriptors' subjects and questions, one per line (empty for an
    undescribed fact). Both are search keys: no hit carries them."""

    fact_id: UUID
    body: str
    recorded_at: datetime
    writer: UUID | None
    subject: str | None = None
    identifiers: tuple[str, ...] = ()
    descriptor_text: str = ""


@dataclass(frozen=True, slots=True)
class VectorEvidence:
    """Semantic evidence already validated and reconciled against the
    allowed set: clause grades by fact, every semantic member, and the
    pooled whole-body grades of members (``pooled``), which then order the
    vector side (fused/v2). ``pooled`` is None for a source that supplies
    no pooled grades (any source but PostgreSQL's staged one); its clause
    grades order the vector side as before (fused/v1). ``graded`` is false
    for a source that answers members only and never grades (the legacy
    index); a graded source may still return no grades. ``raised`` says that
    the source applied ``semantic_evidence.raised_grade`` to the pooled grades, which only the
    policy string shows; it needs ``pooled``."""

    grades: Mapping[UUID, float]
    members: Set[UUID]
    graded: bool = True
    bounded_membership: bool = False
    pooled: Mapping[UUID, float] | None = None
    raised: bool = False


def fused_v2(vectors: VectorEvidence | None) -> bool:
    """Whether ``rank`` takes the fused/v2 path for this evidence (the
    staged PostgreSQL source answered, with pooled grades): the one path on
    which descriptors take part in ranking."""
    return vectors is not None and vectors.graded is True and vectors.pooled is not None


@dataclass(frozen=True, slots=True)
class Predecessor:
    """A fact the successor superseded, visible under history's rule."""

    fact_id: UUID
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class Hit:
    """``units`` is the displayed score in millionths, never higher than the
    hit above it; ``fused`` is the fact's own fused score."""

    fact_id: UUID
    units: int
    fused: int
    lists: tuple[str, ...]
    relevant: bool
    superseded_by: UUID | None = None

    @property
    def relevance_score(self) -> float:
        return self.units / UNIT_SCALE


@dataclass(frozen=True, slots=True)
class Ranked:
    intent: Intent
    hits: tuple[Hit, ...]
    folded: tuple[tuple[UUID, UUID], ...]
    # Facts moved after the subject window (dropped if SUBJECT_CAP_DROPS).
    subject_capped: tuple[UUID, ...]
    lists: tuple[str, ...]
    policy: str


# ---------------------------------------------------------------- query

_RAW_WORD = re.compile(r"\w+")
# "before" is not a cue: "the last Friday before Christmas" asks for no
# history, and office language says it often (v2.0.2).
_HISTORY_WORDS = frozenset(
    {"previous", "previously", "formerly", "earlier", "originally"}
)
_HISTORY_PAIRS = frozenset({("used", "to"), ("changed", "from")})


def read_query(query: str, intent: str | None = None) -> Intent:
    """The caller's hint when given; otherwise ``lookup`` for a short query
    with an identifier, ``history`` for one with a history word, else
    ``current``."""
    if intent is not None:
        if type(intent) is not str or intent not in INTENTS:
            raise ValueError("invalid_intent")
        return cast(Intent, intent)
    if identifiers(query, body=False) and (
        len(lexical.tokens(query)) <= LOOKUP_MAX_TOKENS
    ):
        return "lookup"
    words = _RAW_WORD.findall(query.casefold())
    if not _HISTORY_WORDS.isdisjoint(words) or not _HISTORY_PAIRS.isdisjoint(
        zip(words, words[1:], strict=False)
    ):
        return "history"
    return "current"


# A recall query worded as a question retrieves far less than the statement
# the caller expects to find, so the transport refuses one unless the caller
# insists (``as_given``). May, might, shall and am are deliberately absent:
# a statement can begin "May 2026 ...".
_QUESTION_OPENERS = frozenset(
    {
        "who",
        "whom",
        "whose",
        "what",
        "when",
        "where",
        "why",
        "how",
        "which",
        "is",
        "are",
        "was",
        "were",
        "do",
        "does",
        "did",
        "can",
        "could",
        "should",
        "would",
        "will",
        "has",
        "have",
        "had",
    }
)
# An opener with a clitic (what's, who'd, where're); n't is absent, since
# "Don't deploy on Fridays" is a statement.
_QUESTION_CLITICS = frozenset({"s", "re", "d", "ll", "ve"})
# Stripped from both ends of the first word: quotes, brackets, punctuation.
_WORD_EDGE = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~¡«»¿‘’“”…"


def question_shaped(query: str) -> bool:
    """Whether a recall query is worded as a question: after trimming, it
    ends with ``?``, or its first whitespace-delimited word, stripped of
    edge punctuation and case-folded, is an opener in
    ``_QUESTION_OPENERS``, alone or with a clitic. Pure and linear in the
    query; an empty query is not a question (validation refuses it).

    The edge set ``_WORD_EDGE`` is deliberately limited: ASCII punctuation,
    quotes and brackets, plus the inverted marks, guillemets, curly quotes
    and ellipsis. Other Unicode punctuation is not stripped, so a word
    opened by an em or en dash or a CJK bracket (``「What``) is not an
    opener, and only the ASCII ``?`` ends a question."""
    text = query.strip()
    if text.endswith("?"):
        return True
    head = text.split(None, 1)
    if not head:
        return False
    word = head[0].strip(_WORD_EDGE).casefold()
    if word in _QUESTION_OPENERS:
        return True
    base, apostrophe, clitic = word.replace("’", "'").partition("'")
    return (
        bool(apostrophe) and base in _QUESTION_OPENERS and clitic in _QUESTION_CLITICS
    )


# ---------------------------------------------------------------- identifiers

_SEPARATOR = re.compile(r"([.\-_/:@])")
# As lexical's compound: anchored at a word start, so linear in the text.
_COMPOUND = re.compile(r"(?<![^\W_])[^\W_]+(?:[.\-_/:@][^\W_]+)+")
_DOTTED = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+)(?!\w|\.\d)")
_HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
_DIGIT = re.compile(r"\d")
_HEX_LETTER = re.compile(r"[a-f]")
_NUMBERED = re.compile(r"(?:\b(?:pr|pull request|issue)\s*(?:#\s*)?|#)(\d+)\b(?!\.\d)")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


def _has_letter(text: str) -> bool:
    """A letter is a character for which ``str.isalpha`` is true (Unicode
    categories L*): ``é`` counts, numerics that are not letters such as
    ``²`` or ``⅕`` do not."""
    return any(character.isalpha() for character in text)


def _reference(digits: str) -> str:
    """A numbered reference's key, normalised as text and never through
    ``int``, so a reference of any length costs time linear in its digits:
    each decimal digit as its ASCII digit, leading zeros dropped, ``0``
    kept."""
    ascii_digits = "".join(str(unicodedata.decimal(d)) for d in digits)
    return "#" + (ascii_digits.lstrip("0") or "0")


def _iso_date(year: str, month: str, day: str) -> bool:
    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def identifiers(text: str, *, body: bool) -> frozenset[str]:
    """Exact keys, casefolded, by five fixed patterns: dotted numbers
    (``v`` dropped); hex runs of 7 to 40 with a digit and a letter, as
    ``hex:`` and their first seven; ``#n``, ``PR n``, ``issue n`` as ``#n``
    (leading zeros dropped); ISO dates that exist in the calendar (years 1
    to 9999) as ``date:YYYY-MM-DD``; compounds joined by ``. - _ / : @``
    that contain a letter (``_has_letter``). With ``body``, a compound of
    at most ``MAX_SPLIT_PARTS`` parts also yields every run of two or more
    of its parts that contains a letter; a longer one yields only itself."""
    text = text.casefold()
    found: set[str] = set(_DOTTED.findall(text))
    found.update(
        "hex:" + run[:7]
        for run in _HEX.findall(text)
        if _DIGIT.search(run) and _HEX_LETTER.search(run)
    )
    found.update(_reference(number) for number in _NUMBERED.findall(text))
    for year, month, day in _ISO_DATE.findall(text):
        if _iso_date(year, month, day):
            found.add(f"date:{year}-{month}-{day}")
    for match in _COMPOUND.finditer(text):
        compound = match.group()
        if not _has_letter(compound):
            continue
        found.add(compound)
        if not body:
            continue
        pieces = _SEPARATOR.split(compound)
        parts, separators = pieces[0::2], pieces[1::2]
        if len(parts) > MAX_SPLIT_PARTS:
            continue
        for first in range(len(parts)):
            for last in range(first + 2, len(parts) + 1):
                if (first, last) == (0, len(parts)):
                    continue
                run = parts[first] + "".join(
                    separators[k] + parts[k + 1] for k in range(first, last - 1)
                )
                if _has_letter(run):
                    found.add(run)
    return frozenset(found)


def _author_keys(
    given: Sequence[str], namespace: str = SHARED_CACHE_NAMESPACE
) -> frozenset[str]:
    """Each given identifier's casefolded text and its own keys, the keys
    read through the profile cache (an identifier's profile holds exactly
    ``identifiers(text, body=True)``), so that a fact's sixteen descriptor
    identifiers are expanded once, not on every identifier query."""
    keys: set[str] = set()
    for text in given:
        keys.add(text.casefold())
        keys.update(profile(text, namespace).keys)
    return frozenset(keys)


# Every key ``identifiers(text, body=True)`` yields, and the casefolded text
# itself, is a substring of ``text.casefold()``, apart from three forms: a
# hex key (``hex:`` and a substring) and a date key (``date:`` and a
# substring), whose rest after the prefix is one; and a numbered reference
# (``#`` and digits normalised), which is one of the text's own numbered
# references, found as ``identifiers`` finds them.
_KEY_PREFIXES = ("hex:", "date:")


@dataclass(frozen=True, slots=True)
class _Probes:
    """What a descriptor identifier must hold, casefolded, to have any of
    the query's keys among its own: one of ``cores`` as a substring, or one
    of ``references`` (the query's numbered-reference keys) among its own
    numbered references. A necessary condition: an identifier that meets it
    is expanded and intersected as before."""

    cores: tuple[str, ...]
    references: frozenset[str]


def _probes(query_keys: Set[str]) -> _Probes:
    references = frozenset(key for key in query_keys if key.startswith("#"))
    cores: list[str] = []
    for key in sorted(query_keys - references):
        for prefix in _KEY_PREFIXES:
            if key.startswith(prefix):
                key = key[len(prefix) :]
                break
        cores.append(key)
    return _Probes(tuple(cores), references)


def _may_name(probes: _Probes, text: str) -> bool:
    """False only if no query key is among ``text``'s own keys (its
    casefolded text and ``identifiers(text, body=True)``)."""
    folded = text.casefold()
    if any(core in folded for core in probes.cores):
        return True
    return bool(probes.references) and any(
        _reference(number) in probes.references for number in _NUMBERED.findall(folded)
    )


def _named_keys(
    probes: _Probes, given: Sequence[str], namespace: str = SHARED_CACHE_NAMESPACE
) -> frozenset[str]:
    """``_author_keys`` of only those of ``given`` that may hold a query
    key: its intersection with the query's keys is exactly that of
    ``_author_keys(given)``, but an identifier that cannot match is neither
    expanded nor cached, so an identifier query costs a substring test per
    descriptor identifier, not a profile each."""
    return _author_keys([t for t in given if _may_name(probes, t)], namespace)


def fact_keys(
    candidate: Candidate, cache_namespace: str = SHARED_CACHE_NAMESPACE
) -> frozenset[str]:
    """A fact's identifier keys: its body's, and for each identifier its
    descriptors give, the casefolded text and its own keys."""
    keys = profile(candidate.body, cache_namespace).keys
    if not candidate.identifiers:
        return keys
    return keys | _author_keys(candidate.identifiers, cache_namespace)


# ---------------------------------------------------------------- body profiles


@dataclass(frozen=True, slots=True)
class BodyProfile:
    """Everything the pipeline reads from one body, a function of its text
    alone. Every container is immutable (``counts`` is a read-only view of
    a private dict), so a cached profile cannot be changed through any
    caller. Equal strings among the three collections are one object, which
    keeps an entry small."""

    counts: Mapping[str, int]
    length: int
    words: frozenset[str]
    keys: frozenset[str]

    @property
    def tokens(self) -> KeysView[str]:
        """The distinct content tokens: ``lexical.tokens`` of the body."""
        return self.counts.keys()


def _build_profile(body: str) -> BodyProfile:
    counts = lexical.counts(body)
    shared = {token: token for token in counts}
    words = frozenset(shared.setdefault(w, w) for w in lexical.words(body))
    keys = frozenset(shared.setdefault(k, k) for k in identifiers(body, body=True))
    return BodyProfile(MappingProxyType(counts), sum(counts.values()), words, keys)


# The cache's charge budget, counted by ``_charge``.
_PROFILE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_PROFILE_CACHE_MAX_LENGTH = 4096
_PROFILE_CACHE_ENTRY_BYTES = 256
# Keyed by (namespace, body): an entry built under one namespace is never a
# hit under another, so one realm's rankings cannot warm entries another
# realm reads. The byte budget is shared, so one namespace's entries can
# still evict another's, as with lexical's body cache.
_profile_cache: OrderedDict[tuple[str, str], tuple[BodyProfile, int]] = OrderedDict()
_profile_cache_lock = Lock()
_profile_cache_bytes = 0


def _charge(body: str, found: BodyProfile) -> int:
    # Each distinct string object once: equal strings are shared.
    strings = {id(s): s for s in (*found.counts, *found.words, *found.keys)}
    return (
        _PROFILE_CACHE_ENTRY_BYTES
        + getsizeof(body)
        + getsizeof(found)
        + getsizeof(found.counts)
        + getsizeof(dict(found.counts))  # the private dict behind the view
        + getsizeof(found.words)
        + getsizeof(found.keys)
        + sum(map(getsizeof, strings.values()))
    )


def profile(body: str, namespace: str = SHARED_CACHE_NAMESPACE) -> BodyProfile:
    """The body's profile, from the process-local cache when present, looked
    up only among entries built under ``namespace``. The cache follows
    lexical's body cache: bodies of up to 4,096 characters, a 64 MiB charge
    budget shared by every namespace, least recently used evicted first."""
    global _profile_cache_bytes
    # A str subclass can override equality or casefold: never cached.
    if (
        type(body) is not str
        or type(namespace) is not str
        or len(body) > _PROFILE_CACHE_MAX_LENGTH
    ):
        return _build_profile(body)
    key = (namespace, body)
    with _profile_cache_lock:
        cached = _profile_cache.get(key)
        if cached is not None:
            try:
                _profile_cache.move_to_end(key)
            except BaseException:
                _profile_cache.clear()
                _profile_cache_bytes = 0
                raise
            return cached[0]
    found = _build_profile(body)
    size = _charge(body, found)
    with _profile_cache_lock:
        if key not in _profile_cache:  # Another thread may have finished.
            try:
                _profile_cache[key] = (found, size)
                _profile_cache_bytes += size
                while _profile_cache_bytes > _PROFILE_CACHE_MAX_BYTES:
                    _, (_, freed) = _profile_cache.popitem(last=False)
                    _profile_cache_bytes -= freed
            except BaseException:
                _profile_cache.clear()
                _profile_cache_bytes = 0
                raise
    return found


def _reset_profile_cache() -> None:
    global _profile_cache_bytes
    with _profile_cache_lock:
        _profile_cache.clear()
        _profile_cache_bytes = 0


# ---------------------------------------------------------------- arithmetic


def _bm25_at(
    lengths: Sequence[int],
    cues: Sequence[str],
    postings: Mapping[str, Sequence[int]],
    frequencies: Mapping[str, Sequence[int]],
) -> dict[int, float]:
    """BM25 by position over a population of ``len(lengths)`` bodies;
    ``cues`` sorted, ``postings`` the positions holding each cue, and
    ``frequencies`` alongside them each such position's count of the cue."""
    population = len(lengths)
    if not population:
        return {}
    average = sum(lengths) / population
    idf = {
        t: math.log(
            1 + (population - len(postings[t]) + 0.5) / (len(postings[t]) + 0.5)
        )
        for t in cues
    }
    # Each position's terms are added in sorted cue order, as a loop over
    # the cues per position would, so the floats are the same; but only the
    # (cue, position) pairs that match are visited.
    norms: dict[int, float] = {}
    scores: dict[int, float] = {}
    for token in cues:
        for position, tf in zip(postings[token], frequencies[token], strict=True):
            norm = norms.get(position)
            if norm is None:
                norm = K1 * (1 - B + B * lengths[position] / average) if average else K1
                norms[position] = norm
            scores[position] = scores.get(position, 0.0) + idf[token] * tf * (
                K1 + 1
            ) / (tf + norm)
    return dict(sorted(scores.items()))


def bm25(
    bodies: Mapping[UUID, Mapping[str, int]], query_tokens: Set[str]
) -> dict[UUID, float]:
    """BM25 (k1 1.2, b 0.4) of every body that shares a query token, with
    N, df and the average length taken over exactly ``bodies``. Query tokens
    are summed in sorted order, so the result does not depend on hashing. A
    token counted zero times is not held: it adds to no df and no score."""
    if not bodies or not query_tokens:
        return {}
    identities = list(bodies)
    lengths = [sum(bodies[i].values()) for i in identities]
    counts = [{t: n for t, n in bodies[i].items() if n} for i in identities]
    cues = sorted(query_tokens)
    postings, frequencies = _postings(counts, cues)
    scores = _bm25_at(lengths, cues, postings, frequencies)
    return {identities[p]: s for p, s in scores.items()}


def _postings(
    counts: Sequence[Mapping[str, int]], cues: Sequence[str]
) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """For each cue, the positions whose counts hold it, in position order,
    and alongside them each one's count of it. Each body is probed from the
    smaller side: its own tokens against the cues, or the cues against its
    tokens, so the work is the sum over bodies of the lesser of the two
    sizes, not bodies times cues."""
    postings: dict[str, list[int]] = {t: [] for t in cues}
    frequencies: dict[str, list[int]] = {t: [] for t in cues}
    cue_set = frozenset(cues)
    for position, c in enumerate(counts):
        for token in _held(c, cues, cue_set):
            postings[token].append(position)
            frequencies[token].append(c[token])
    return postings, frequencies


def _held(
    counts: Mapping[str, int], cues: Sequence[str], cue_set: Set[str]
) -> list[str]:
    """The cues ``counts`` holds, probed from the smaller side."""
    if len(counts) < len(cue_set):
        return [t for t in counts if t in cue_set]
    return [t for t in cues if t in counts]


def _shares(have: Set[str], wanted: Set[str]) -> bool:
    """Whether the two sets meet, probed from the smaller side."""
    if len(have) < len(wanted):
        return any(w in wanted for w in have)
    return any(w in have for w in wanted)


@dataclass(frozen=True, slots=True)
class _BodyRead:
    """What ranking keeps of one body's profile: its length, the counts of
    the query tokens it holds, how many query identifier keys it shares and
    whether it shares a raw query word."""

    length: int
    held: Mapping[str, int]
    shared_keys: int
    shares_word: bool


def _read_body(
    candidate: Candidate,
    namespace: str,
    cues: Sequence[str],
    cue_set: Set[str],
    query_keys: Set[str],
    query_words: Set[str] | None,
    probes: _Probes,
    named: Sequence[str],
) -> _BodyRead:
    """One body read through its profile, which is released on return.
    ``named`` are the descriptor identifiers that take part (none off the
    fused/v2 path)."""
    found = profile(candidate.body, namespace)
    held = {t: found.counts[t] for t in _held(found.counts, cues, cue_set)}
    shared = 0
    if query_keys:
        keys = (
            found.keys | _named_keys(probes, named, namespace) if named else found.keys
        )
        shared = len(query_keys & keys) if keys else 0
    words = query_words is not None and _shares(found.words, query_words)
    return _BodyRead(found.length, held, shared, words)


def rrf_units(ranks: Sequence[int], active: int) -> int:
    """``10^6 * (k + 1) / active * sum(1 / (k + rank))``, rounded half up,
    computed exactly in integers. First in every active list gives 10^6."""
    if type(active) is not int or active < 0 or len(ranks) > active:
        raise ValueError("invalid_rank_input")
    if any(type(r) is not int or r < 1 for r in ranks):
        raise ValueError("invalid_rank_input")
    if not ranks:
        return 0
    terms = [RRF_K + r for r in ranks]
    denominator = math.prod(terms)
    numerator = sum(denominator // term for term in terms)
    scaled = UNIT_SCALE * (RRF_K + 1) * numerator
    return (2 * scaled + active * denominator) // (2 * active * denominator)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _micros(moment: datetime) -> int:
    if type(moment) is not datetime or moment.tzinfo is None:
        raise ValueError("invalid_recorded_at")
    return (moment - _EPOCH) // _MICROSECOND


def _ranks_at(
    scores: Mapping[int, int], micros: Sequence[int], order_ids: Sequence[int]
) -> dict[int, int]:
    """Distinct ranks 1, 2, 3 ... by score descending, newest, then id;
    only the first LIST_DEPTH."""
    ordered = sorted(scores, key=lambda p: (-scores[p], -micros[p], order_ids[p]))
    return {position: n for n, position in enumerate(ordered[:LIST_DEPTH], 1)}


def _convex(
    components: Sequence[tuple[int, Mapping[int, int], int]],
) -> tuple[dict[int, int], dict[int, int]]:
    """Each position's exact convex score and its units. A component is
    ``(weight, values, best)`` with every value in ``[0, best]`` and
    ``best`` positive. The exact score is ``sum(weight * value * D /
    best)`` with ``D`` the product of the bests, an integer that orders as
    the true score does; the units are ``10^6 * exact / (D * sum of
    weights)``, rounded half up, so a position best in every component
    scores 10^6."""
    total = sum(weight for weight, _, _ in components)
    scale = math.prod(best for _, _, best in components)
    exact: dict[int, int] = {}
    for weight, values, best in components:
        factor = weight * (scale // best)
        for position, value in values.items():
            if value:
                exact[position] = exact.get(position, 0) + factor * value
    denominator = 2 * total * scale
    units = {
        p: (2 * UNIT_SCALE * score + total * scale) // denominator
        for p, score in exact.items()
    }
    return exact, units


def _displayed(fused: Sequence[int], tiers: Sequence[int]) -> list[int]:
    """Scores that follow the order. In a lookup a first-tier score is
    ``TIER_FLOOR + fused // 2`` and any other ``fused // 2``; otherwise the
    fused score itself. Then each score is the lesser of its own and the one
    above it, so a fact moved down by set selection never shows more than
    the hit above it."""
    shown: list[int] = []
    for units, tier in zip(fused, tiers, strict=True):
        if tier == 0:
            units = TIER_FLOOR + units // 2
        elif tier == 1:
            units = units // 2
        shown.append(min(units, shown[-1]) if shown else units)
    return shown


# ---------------------------------------------------------------- policy

_LIST_TEXT = MappingProxyType(
    {
        IDENTIFIERS: "identifiers",
        BODY_VECTORS: f"body vectors (grade rank, depth {LIST_DEPTH})",
        DESCRIPTOR_WORDS: "descriptor words (relevance only)",
    }
)
_POOLED_TEXT = f"body vectors (pooled cosine, depth {LIST_DEPTH})"
_RAISED_TEXT = (
    f"body vectors (pooled cosine, the best {STATEMENT_DEPTH} raised half-way "
    f"to their best statement, depth {LIST_DEPTH})"
)
_NAMED_TEXT = "identifiers (body and descriptors)"
_BM25_TEXT = f"body words (BM25 k1 {K1} b {B}, scope statistics)"
_COUNT_TEXT = "body words (content-token count)"
_JOINED_TEXT = (
    f"body words (BM25 k1 {K1} b {B} over body and descriptors, scope statistics)"
)
_CONVEX_TEXT = (
    "; convex fusion of scores over each list's best, weights "
    f"identifiers {W_IDENTIFIERS} words {W_WORDS} vectors {W_VECTORS}"
)
RELEVANT_SUFFIX = "; relevant_only: word, identifier or semantic-member match"
UNFILTERED_SUFFIX = "; no cutoff or reinforcement"
SEMANTIC_UNAVAILABLE = "; semantic-unavailable"


def policy(
    lists: Sequence[str],
    *,
    words_count: bool,
    lookup_tier: bool,
    relevant_only: bool,
    degraded: bool,
    convex: bool = False,
    descriptor_identifiers: bool = False,
    raised: bool = False,
) -> str:
    """The string naming the active lists, in fixed order: ``fused/v2``
    when the staged PostgreSQL source answered (``convex``), else
    ``fused/v1``. Descriptor words exist only on the fused/v2 path, and
    then the body-words text says that descriptors join the document.
    ``descriptor_identifiers`` (fused/v2 with an identifier list only)
    says that some fact's descriptor identifiers joined the identifier
    keys. A request in which no descriptor took part has the string it had
    before. ``raised`` (fused/v2 with body vectors only) says that pooled
    grades are raised by statements; it states the rule, not that a
    statement changed this answer."""
    if DESCRIPTOR_WORDS in lists and not convex:
        raise ValueError("invalid_rank_input")
    if descriptor_identifiers and not (convex and IDENTIFIERS in lists):
        raise ValueError("invalid_rank_input")
    if raised and not (convex and BODY_VECTORS in lists):
        raise ValueError("invalid_rank_input")
    names = [
        (
            _JOINED_TEXT
            if DESCRIPTOR_WORDS in lists
            else _COUNT_TEXT
            if words_count
            else _BM25_TEXT
        )
        if name == BODY_WORDS
        else _NAMED_TEXT
        if descriptor_identifiers and name == IDENTIFIERS
        else (_RAISED_TEXT if raised else _POOLED_TEXT)
        if convex and name == BODY_VECTORS
        else _LIST_TEXT[name]
        for name in LIST_ORDER
        if name in lists
    ]
    listed = ", ".join(names) or "no lists"
    if convex:
        text = "fused/v2: " + listed + _CONVEX_TEXT
    else:
        text = "fused/v1: " + listed + f"; RRF k {RRF_K}"
    if lookup_tier:
        text += "; identifier tier first, in the upper half of scores"
    text += "; ties newest then id"
    text += RELEVANT_SUFFIX if relevant_only else UNFILTERED_SUFFIX
    return text + SEMANTIC_UNAVAILABLE if degraded else text


def named_lists(policy: str) -> str:
    """``policy`` as recall answers show it: the family and the active lists,
    such as ``fused/v2: identifiers, body words``. ``suggest`` shows it whole:
    its clients check it against a closed set."""
    return re.sub(r" \([^()]*\)", "", policy.partition(";")[0])


def fused_policies(*, relevant_only: bool = True) -> frozenset[str]:
    """Every string ``rank`` can produce, for a closed client check.
    Descriptor words need body words (both need a content token of the
    query) and the fused/v2 path; descriptor identifiers need the
    identifier list and the fused/v2 path; grades raised by statements need
    the fused/v2 path."""
    found: set[str] = set()
    for has_ids in (False, True):
        for has_words in (False, True):
            for has_vectors in (False, True):
                count = not has_vectors and WORDS_ONLY_ORDER == "count"
                for tier in (False, True) if has_ids else (False,):
                    for degraded in (False,) if has_vectors else (False, True):
                        for convex, described in (
                            ((False, False), (True, False), (True, True))
                            if has_vectors and has_words
                            else ((False, False), (True, False))
                            if has_vectors
                            else ((False, False),)
                        ):
                            flags = (has_ids, has_words, described, has_vectors)
                            lists = [
                                name
                                for name, on in zip(LIST_ORDER, flags, strict=True)
                                if on
                            ]
                            for named, raised in (
                                (named, raised)
                                for named in (
                                    (False, True) if convex and has_ids else (False,)
                                )
                                for raised in ((False, True) if convex else (False,))
                            ):
                                found.add(
                                    policy(
                                        lists,
                                        words_count=count,
                                        lookup_tier=tier,
                                        relevant_only=relevant_only,
                                        degraded=degraded,
                                        convex=convex,
                                        descriptor_identifiers=named,
                                        raised=raised,
                                    )
                                )
    return frozenset(found)


# The length normalisation of servers before v3.6, as their policy text
# spells it. Clients and servers are upgraded separately, so a client's
# closed check accepts those strings too; nothing here produces them.
_EARLIER_B_TEXT = "b 0.75"


def earlier_fused_policies(*, relevant_only: bool = True) -> frozenset[str]:
    """The strings of ``fused_policies`` as a server before v3.6 wrote
    them: the same lists and rules, with the earlier BM25 ``b``. No such
    server raised grades by statements, so no string that says so is one."""
    current = f"b {B}"
    return frozenset(
        text.replace(current, _EARLIER_B_TEXT)
        for text in fused_policies(relevant_only=relevant_only)
        if current in text and _RAISED_TEXT not in text
    )


# ---------------------------------------------------------------- the pipeline


def _subject_key(subject: str | None) -> str | None:
    if subject is None:
        return None
    key = " ".join(subject.casefold().split())
    return key or None


def _polarity(body: str) -> frozenset[str]:
    """The polarity words of a body: see ``POLARITY_WORDS``."""
    text = _CONTRACTED_NOT.sub(
        lambda match: f"{_CONTRACTED_STEMS.get(match[1], match[1])} not",
        body.casefold(),
    )
    words = set(_POLARITY_WORD.findall(text))
    if "cannot" in words:
        words |= {"can", "not"}
    return frozenset(words & POLARITY_WORDS)


def _near_duplicate(
    left: Set[str],
    right: Set[str],
    left_body: str,
    right_body: str,
    left_polarity: frozenset[str],
    right_polarity: frozenset[str],
) -> bool:
    if left_polarity != right_polarity:
        return False
    if not left and not right:
        return left_body == right_body
    shared = len(left & right)
    union = len(left) + len(right) - shared
    return JACCARD_DENOMINATOR * shared >= JACCARD_NUMERATOR * union


def rank(
    query: str,
    candidates: Sequence[Candidate],
    *,
    intent: str | None = None,
    vectors: VectorEvidence | None = None,
    degraded: bool = False,
    relevant_only: bool = True,
    predecessors: Mapping[UUID, Sequence[Predecessor]] | None = None,
    writers: Callable[[Sequence[UUID]], Mapping[UUID, UUID]] | None = None,
    fold: bool = True,
    cache_namespace: str = SHARED_CACHE_NAMESPACE,
) -> Ranked:
    """Rank the request's allowed set ``candidates`` for ``query``.

    ``vectors`` is None when no semantic source answered; ``degraded`` says
    a configured source failed. ``predecessors`` maps a fact to the facts it
    superseded that the caller may see; it is read only in ``history``.

    ``writers`` supplies writers lazily: it is called at most once, with
    the ids among the first ``SELECTION_DEPTH`` of the filtered order whose
    ``Candidate.writer`` is None, in that order, and only if there are any.
    A writer given on the candidate always wins; an id the answer omits has
    no writer, and an id it was not asked for is ignored. Folding reads
    writers only within that depth, so the result equals passing every
    writer up front. With ``fold`` false nothing folds and ``writers`` is
    never called.

    ``cache_namespace`` is opaque: body profiles are cached and found only
    under it (the service passes the realm). It never changes the result."""
    if type(query) is not str or type(relevant_only) is not bool:
        raise ValueError("invalid_rank_input")
    if type(fold) is not bool or (writers is not None and not callable(writers)):
        raise ValueError("invalid_rank_input")
    if type(degraded) is not bool or (degraded and vectors is not None):
        raise ValueError("invalid_rank_input")
    if vectors is not None and type(vectors.graded) is not bool:
        raise ValueError("invalid_rank_input")
    raised = vectors is not None and vectors.raised
    if type(raised) is not bool or (raised and not fused_v2(vectors)):
        raise ValueError("invalid_rank_input")
    reading = read_query(query, intent)
    facts = list(candidates)
    position_of: dict[UUID, int] = {}
    for position, candidate in enumerate(facts):
        if (
            type(candidate) is not Candidate
            or candidate.fact_id in position_of
            or type(candidate.descriptor_text) is not str
        ):
            raise ValueError("invalid_candidate")
        position_of[candidate.fact_id] = position
    size = len(facts)
    micros = [_micros(c.recorded_at) for c in facts]
    # UUIDs order as their canonical strings do: fixed-width lower-case hex.
    order_ids = [c.fact_id.int for c in facts]
    query_tokens = lexical.tokens(query)
    query_keys = identifiers(query, body=False)
    probes = _probes(query_keys)
    cues = sorted(query_tokens)
    cue_set = frozenset(cues)
    # Descriptors take part on the fused/v2 path alone: there a described
    # fact's words document is its body and its descriptor text together
    # (decided by measurement: a separate descriptor list favours described
    # facts whatever the query), and its descriptor identifiers join its
    # identifier keys. On every other path ranking reads no descriptor.
    convex = fused_v2(vectors)
    # The word that makes a fact relevant: on fused/v2 a rare shared content
    # token (RARE_TOKEN_PERCENT); on the other paths each keeps
    # its earlier reach: with graded evidence a shared raw word, as
    # lexical-graded/v4; without it (no source, degraded, or members only)
    # a shared content token, as lexical-age/v2, so a common word alone
    # does not make a fact relevant.
    raw_words = vectors is not None and vectors.graded and not convex
    query_words = lexical.words(query) if raw_words else None
    # One pass reads every body, keeping only what the later steps use; no
    # profile is held beyond its own body's turn, so bodies too long to
    # cache are never all held at once. The count order keeps how many
    # query tokens each body holds; BM25 keeps, per query token, the
    # positions holding it and alongside them the counts, not a copy of
    # them per body.
    words_count = vectors is None and WORDS_ONLY_ORDER == "count"
    lengths: list[int] = []
    word_scores: dict[int, int] = {}
    postings: dict[str, list[int]] = {t: [] for t in cues}
    frequencies: dict[str, list[int]] = {t: [] for t in cues}
    shared_keys: dict[int, int] = {}
    word_match: set[int] = set()
    # Each described fact's descriptor length and query-token counts.
    described: dict[int, tuple[int, dict[str, int]]] = {}
    for position, candidate in enumerate(facts):
        read = _read_body(
            candidate,
            cache_namespace,
            cues,
            cue_set,
            query_keys,
            query_words,
            probes,
            candidate.identifiers if convex else (),
        )
        doc_held = dict(read.held)
        length = read.length
        if convex and candidate.descriptor_text:
            extra = profile(candidate.descriptor_text, cache_namespace)
            length += extra.length
            descriptor_held = {
                t: extra.counts[t] for t in _held(extra.counts, cues, cue_set)
            }
            if descriptor_held:
                doc_held = {
                    t: doc_held.get(t, 0) + descriptor_held.get(t, 0)
                    for t in sorted(doc_held.keys() | descriptor_held.keys())
                }
                described[position] = (extra.length, descriptor_held)
            else:
                described[position] = (extra.length, {})
        lengths.append(length)
        if doc_held:
            if words_count:
                word_scores[position] = len(doc_held)
            else:
                for token, tf in doc_held.items():
                    postings[token].append(position)
                    frequencies[token].append(tf)
        if read.shared_keys:
            shared_keys[position] = read.shared_keys
        if read.shares_word:
            word_match.add(position)

    lists: dict[str, dict[int, int]] = {}
    descriptor_scores: dict[int, int] = {}
    if query_keys:
        lists[IDENTIFIERS] = _ranks_at(shared_keys, micros, order_ids)
    if cues:
        if not words_count:
            word_scores = {
                p: math.floor(score * _BM25_SCALE + 0.5)
                for p, score in _bm25_at(lengths, cues, postings, frequencies).items()
            }
        lists[BODY_WORDS] = _ranks_at(word_scores, micros, order_ids)
        if described:
            # Named only (the policy keeps its "relevance only" label for
            # clients' closed check): BM25 over the descriptor texts alone.
            described_order = sorted(described)
            descriptor_postings: dict[str, list[int]] = {t: [] for t in cues}
            descriptor_frequencies: dict[str, list[int]] = {t: [] for t in cues}
            for index, position in enumerate(described_order):
                for token, tf in described[position][1].items():
                    descriptor_postings[token].append(index)
                    descriptor_frequencies[token].append(tf)
            descriptor_scores = {
                described_order[index]: math.floor(score * _BM25_SCALE + 0.5)
                for index, score in _bm25_at(
                    [described[p][0] for p in described_order],
                    cues,
                    descriptor_postings,
                    descriptor_frequencies,
                ).items()
            }
            lists[DESCRIPTOR_WORDS] = _ranks_at(descriptor_scores, micros, order_ids)
    semantic: set[int] = set()
    if vectors is not None:
        grades: dict[int, int] = {}
        for identity, grade in vectors.grades.items():
            graded_at = position_of.get(identity)
            if graded_at is None:
                continue
            if (
                type(grade) is not float
                or not math.isfinite(grade)
                or not 0 <= grade <= 1
            ):
                raise ValueError("invalid_grade")
            grades[graded_at] = math.floor(grade * _GRADE_SCALE + 0.5)
        vector_ranks = _ranks_at(grades, micros, order_ids)
        tail = len(grades) + 1
        semantic.update(grades)
        ungraded: dict[int, int] = {}
        for identity in vectors.members:
            member_at = position_of.get(identity)
            if member_at is None:
                continue
            semantic.add(member_at)
            if tail <= LIST_DEPTH and member_at not in grades:
                ungraded[member_at] = 0
        if vectors.bounded_membership:
            # Pooled-only facts share the legacy tail score, but each occupies
            # a slot. When the tail overflows, newest then UUID selects it.
            slots = LIST_DEPTH - len(vector_ranks)
            selected_tail = _ranks_at(ungraded, micros, order_ids)
            vector_ranks.update(
                (p, tail) for p, r in selected_tail.items() if r <= slots
            )
            semantic = set(vector_ranks)
        else:
            vector_ranks.update((p, tail) for p in ungraded)
        lists[BODY_VECTORS] = vector_ranks
    # With pooled grades the vector side is ordered by the pooled
    # whole-body grade, cut at LIST_DEPTH; clause grades only confer
    # membership. Every pooled grade of the allowed set counts, including
    # one whose fact holds no place in the bounded vector list: a full
    # list of clause grades must not hide the best pooled grade.
    pooled: dict[int, int] = {}
    if convex:
        assert vectors is not None and vectors.pooled is not None
        for identity, grade in vectors.pooled.items():
            pooled_at = position_of.get(identity)
            if pooled_at is None:
                continue
            if (
                type(grade) is not float
                or not math.isfinite(grade)
                or not 0 <= grade <= 1
            ):
                raise ValueError("invalid_grade")
            pooled[pooled_at] = math.floor(grade * _GRADE_SCALE + 0.5)
    pooled_ranks = _ranks_at(pooled, micros, order_ids)

    active = len(lists)
    names = tuple(name for name in LIST_ORDER if name in lists)
    tier = reading == "lookup" and IDENTIFIERS in lists
    identifier_ranks = lists.get(IDENTIFIERS, {})
    vector_ranks = lists.get(BODY_VECTORS, {})
    fused = [0] * size
    # What orders the result: the fused units on the words-only path, the
    # exact convex score with pooled grades.
    exact = fused
    held: list[tuple[str, ...]] = [()] * size
    for position in {p for ranks in lists.values() for p in ranks}:
        these = tuple(name for name in names if position in lists[name])
        held[position] = these
        if not convex:
            fused[position] = rrf_units([lists[n][position] for n in these], active)
    if convex:
        components: list[tuple[int, Mapping[int, int], int]] = []
        for weight, name, scores in (
            (W_IDENTIFIERS, IDENTIFIERS, shared_keys),
            (W_WORDS, BODY_WORDS, word_scores),
        ):
            values = {p: scores[p] for p in lists.get(name, {})}
            best = max(values.values(), default=0)
            if weight and best > 0:
                components.append((weight, values, best))
        if pooled_ranks:
            ceiling = max(pooled[p] for p in pooled_ranks)
            floor = min(pooled[p] for p in pooled_ranks)
            if ceiling > floor:
                values = {p: pooled[p] - floor for p in pooled_ranks}
                components.append((W_VECTORS, values, ceiling - floor))
            else:
                # Every pooled grade in depth is the best one.
                components.append((W_VECTORS, dict.fromkeys(pooled_ranks, 1), 1))
        scores_exact, units = _convex(components)
        exact = [0] * size
        for position, score in scores_exact.items():
            exact[position] = score
            fused[position] = units[position]
    # A shared word (a rare content token on fused/v2, else a raw word or
    # content token as read above), an identifier, and a semantic member.
    # Staged PostgreSQL advice requires a vector rank; legacy advice can
    # confer membership beyond the list's ranking depth.
    if convex:
        # A rare content token, counted over the words document (body and
        # descriptors), so one held only by a fact's descriptors counts too.
        limit = max(size * RARE_TOKEN_PERCENT // 100, RARE_TOKEN_FLOOR)
        word_relevant = {
            p for held_by in postings.values() if len(held_by) <= limit for p in held_by
        }
    else:
        word_relevant = word_match if raw_words else set(word_scores)
    relevant = [
        position in word_relevant or position in shared_keys or position in semantic
        for position in range(size)
    ]
    ordered = sorted(
        (p for p in range(size) if relevant[p] or not relevant_only),
        key=lambda p: (
            0 if tier and p in identifier_ranks else 1,
            -exact[p],
            -micros[p],
            order_ids[p],
        ),
    )
    del word_scores, postings, frequencies, word_match, descriptor_scores
    # Selection reads content tokens only for near-duplicate checks within
    # the first SELECTION_DEPTH, so it fetches those profiles when it asks.
    window_tokens: dict[int, KeysView[str]] = {}

    def tokens_at(position: int) -> KeysView[str]:
        if position not in window_tokens:
            window_tokens[position] = profile(
                facts[position].body, cache_namespace
            ).tokens
        return window_tokens[position]

    window_polarity: dict[int, frozenset[str]] = {}

    def polarity_at(position: int) -> frozenset[str]:
        if position not in window_polarity:
            window_polarity[position] = _polarity(facts[position].body)
        return window_polarity[position]

    kept: list[int] = []
    moved: list[int] = []
    folded: list[tuple[UUID, UUID]] = []
    capped: list[UUID] = []
    by_writer: dict[UUID, list[int]] = {}
    per_subject: dict[str, int] = {}
    rest: list[int] = []
    # Writers as folding reads them: only within SELECTION_DEPTH, and none
    # at all when folding is off.
    writer_at: dict[int, UUID] = {}
    if fold:
        window = ordered[:SELECTION_DEPTH]
        for position in window:
            given = facts[position].writer
            if given is not None:
                writer_at[position] = given
        asked = [facts[p].fact_id for p in window if p not in writer_at]
        if writers is not None and asked:
            answer = writers(asked)
            for position in window:
                if position in writer_at:
                    continue
                answered = answer.get(facts[position].fact_id)
                if answered is None:
                    continue
                if type(answered) is not UUID:
                    raise ValueError("invalid_writer")
                writer_at[position] = answered
    for index, position in enumerate(ordered):
        if index >= SELECTION_DEPTH and len(kept) >= SUBJECT_WINDOW:
            rest = ordered[index:]
            break
        candidate = facts[position]
        writer = writer_at.get(position)
        if writer is not None and index < SELECTION_DEPTH:
            into = next(
                (
                    other
                    for other in by_writer.get(writer, ())
                    if _near_duplicate(
                        tokens_at(position),
                        tokens_at(other),
                        candidate.body,
                        facts[other].body,
                        polarity_at(position),
                        polarity_at(other),
                    )
                ),
                None,
            )
            if into is not None:
                folded.append((candidate.fact_id, facts[into].fact_id))
                continue
        subject = _subject_key(candidate.subject)
        if subject is not None and len(kept) < SUBJECT_WINDOW:
            if per_subject.get(subject, 0) >= SUBJECT_CAP:
                capped.append(candidate.fact_id)
                if not SUBJECT_CAP_DROPS:
                    moved.append(position)
                continue
            per_subject[subject] = per_subject.get(subject, 0) + 1
        kept.append(position)
        if writer is not None and index < SELECTION_DEPTH:
            by_writer.setdefault(writer, []).append(position)
        if len(kept) == SUBJECT_WINDOW and moved:
            kept.extend(moved)
            moved.clear()
    kept.extend(moved)
    kept.extend(rest)

    tiers = [(0 if p in identifier_ranks else 1) if tier else 2 for p in kept]
    shown = _displayed([fused[p] for p in kept], tiers)
    hits = [
        Hit(facts[p].fact_id, units, fused[p], held[p], relevant[p])
        for p, units in zip(kept, shown, strict=True)
    ]
    if reading == "history" and predecessors:
        present = {facts[p].fact_id for p in kept}
        placed: list[Hit] = []
        for index, hit in enumerate(hits):
            placed.append(hit)
            if index >= HISTORY_PREDECESSOR_HITS:
                continue
            for previous in predecessors.get(hit.fact_id, ()):
                if type(previous) is not Predecessor:
                    raise ValueError("invalid_predecessor")
            earlier = sorted(
                predecessors.get(hit.fact_id, ()),
                key=lambda p: (-_micros(p.recorded_at), p.fact_id.int),
            )
            for previous in earlier:
                if previous.fact_id in present or previous.fact_id in position_of:
                    continue
                present.add(previous.fact_id)
                # A predecessor shows its successor's displayed score,
                # so scores still never rise down the list.
                placed.append(
                    Hit(previous.fact_id, hit.units, 0, (), True, hit.fact_id)
                )
        hits = placed

    return Ranked(
        reading,
        tuple(hits),
        tuple(folded),
        tuple(capped),
        names,
        policy(
            names,
            words_count=words_count and BODY_WORDS in lists,
            lookup_tier=tier,
            relevant_only=relevant_only,
            degraded=degraded,
            convex=convex,
            descriptor_identifiers=convex
            and IDENTIFIERS in lists
            and any(c.identifiers for c in facts),
            raised=raised,
        ),
    )
