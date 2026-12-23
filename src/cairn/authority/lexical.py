"""Words and content tokens for lexical matching.

``words`` splits text into distinct raw words exactly as v0.11.6 did:
casefolded ``\\w+`` runs, no stop list, no folding and no compounds. When a
grading semantic source answered on the fused/v1 path, recall
(cairn.authority.recall_pipeline) treats a fact sharing one with the query as
relevant; on fused/v2 it needs a shared content token that few facts hold
(``RARE_TOKEN_PERCENT``); otherwise it needs a shared content token. On every
path an identifier shared with the query also makes a fact relevant, and so does the semantic evidence: a grade
or membership, except on the staged PostgreSQL source, where a fact must hold
one of the body-vector list's 256 places (``LIST_DEPTH``) to count. Content
tokens, described below, feed the
pipeline's body-word list (``tokens`` and ``counts``). ``overlap`` counts
shared content tokens; it serves the PostgreSQL word scan of the retrieve
command and the legacy score that ``history`` still discloses.

The raw count keeps v0.11.6's quirks on purpose: a possessive leaves a stray
``s`` word, ``0.5.9`` is three words, and a shared common word such as ``the``
counts as a match.

For content tokens, one rule serves the query and the fact body, so a match
never depends on which side a word stands. A token is counted once however
often it occurs.

- A compound joined by ``. - _ / : @`` (``0.5.9``, ``nginx-exporter``,
  ``26.11.2026``) is one token. Its parts that contain a letter are tokens
  too, so ``exporter`` still finds ``nginx-exporter``. Its bare numbers are
  not: the ``5`` of ``0.5.9`` must not match the ``5`` of ``1.5.0``.
- Plural and tense endings are folded, so ``probes`` matches ``probe``. A
  doubled consonant is not undone: ``running`` does not match ``run``.
- Common words carry no signal and are dropped before folding.

The stop list and the folding rules are English. Text in another language
loses the words that happen to be on the list (German ``was``), and folding
can merge two of its words (French ``fils`` and ``fil``); the rule is the same
on both sides either way.

The process-local body cache keeps fact text and its tokens in memory beyond
the request that read it, and never writes them anywhere. The key is the text
itself, so a caller can only obtain cached tokens by already holding that text.

The cache admits bodies of up to 4,096 characters. Its 32 MiB budget counts
each body string, its frozenset and each token string at the size reported
by ``sys.getsizeof``, plus 256 bytes per entry for bookkeeping. That fits
about 6,500 bodies of around 450 characters. Charges are fixed at admission.
Resident memory also includes the dictionary's backing tables, allocator
slack and any UTF-8 buffers the strings acquire later. One synthetic fill of
6,571 such bodies measured 31.5 MiB with tracemalloc. A fixed-order scan that
visits each distinct cacheable body once per pass gets no hits when their
combined charges exceed the budget and there are no intervening lookups.
Each pass then pays the extra cost of admission and eviction.
"""

import json
import re
from collections import OrderedDict
from functools import lru_cache
from sys import getsizeof
from threading import Lock

STOP_WORDS = frozenset(
    "a an the is are was were be been to of in on at for by with and or not do "
    "does did it its this that these those i you he she we they my your our "
    "their me him her us them who whom what which when where why how as from "
    "into about than then so if but no yes can could will would should may "
    "might must have has had there here".split()
)

# A word is a run of Unicode alphanumeric characters, which includes numerics
# such as "¼"; the underscore is a separator only, so
# "___" is no token and "42_" is 42. The lookbehind pins a match to the start
# of a word. Without it the engine retries from every position inside a long
# unbroken run, which takes quadratic time: a minute for one 64 KiB body.
_COMPOUND = re.compile(r"(?<![^\W_])[^\W_]+(?:[.\-_/:@][^\W_]+)+")
_WORD = re.compile(r"[^\W_]+")
_ENDINGS = (
    ("ies", "y"),
    ("sses", "ss"),
    ("ing", ""),
    ("ed", ""),
    ("es", ""),
    ("s", ""),
)


def _fold(word: str) -> str:
    """Fold one English ending. Short words and non-alphabetic tokens stay."""
    if len(word) < 4 or not word.isalpha():
        return word
    for ending, replacement in _ENDINGS:
        if (
            word.endswith(ending)
            and len(word) - len(ending) >= 3
            and not (ending == "s" and word.endswith("ss"))
        ):
            word = word[: len(word) - len(ending)] + replacement
            break
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def tokens(text: str) -> frozenset[str]:
    """The distinct content tokens of a query or a fact body."""
    text = text.casefold()
    found: set[str] = set()
    for compound in _COMPOUND.finditer(text):
        found.add(compound.group())
        found.update(
            part
            for part in _WORD.findall(compound.group())
            if any(character.isalpha() for character in part)
        )
    found.update(_WORD.findall(_COMPOUND.sub(" ", text)))
    return frozenset(_fold(word) for word in found if word not in STOP_WORDS)


def counts(text: str) -> dict[str, int]:
    """The content tokens of a text as a multiset: every occurrence counts,
    and a compound counts itself and each of its letter-bearing parts. Its
    keys are exactly ``tokens(text)``."""
    text = text.casefold()
    found: list[str] = []
    for compound in _COMPOUND.finditer(text):
        found.append(compound.group())
        found.extend(
            part
            for part in _WORD.findall(compound.group())
            if any(character.isalpha() for character in part)
        )
    found.extend(_WORD.findall(_COMPOUND.sub(" ", text)))
    result: dict[str, int] = {}
    for word in found:
        if word not in STOP_WORDS:
            folded = _fold(word)
            result[folded] = result.get(folded, 0) + 1
    return result


# One recall scores every fact in scope against the same query.
_query_tokens = lru_cache(maxsize=8)(tokens)

_BODY_CACHE_MAX_BYTES = 32 * 1024 * 1024
_BODY_CACHE_MAX_LENGTH = 4096
_BODY_CACHE_ENTRY_BYTES = 256
_body_cache: OrderedDict[str, tuple[frozenset[str], int]] = OrderedDict()
_body_cache_lock = Lock()
_body_cache_bytes = 0


def _body_tokens(body: str) -> frozenset[str]:
    global _body_cache_bytes
    # A str subclass can override equality or casefold. Keep its original path.
    if type(body) is not str or len(body) > _BODY_CACHE_MAX_LENGTH:
        return tokens(body)

    with _body_cache_lock:
        cached = _body_cache.get(body)
        if cached is not None:
            try:
                _body_cache.move_to_end(body)
            except BaseException:
                _body_cache.clear()
                _body_cache_bytes = 0
                raise
            return cached[0]

    found = tokens(body)
    size = (
        _BODY_CACHE_ENTRY_BYTES
        + getsizeof(body)
        + getsizeof(found)
        + sum(map(getsizeof, found))
    )

    with _body_cache_lock:
        if body not in _body_cache:  # Another thread may have finished this miss.
            try:
                _body_cache[body] = (found, size)
                _body_cache_bytes += size
                while _body_cache_bytes > _BODY_CACHE_MAX_BYTES:
                    _, (_, freed) = _body_cache.popitem(last=False)
                    _body_cache_bytes -= freed
            except BaseException:
                _body_cache.clear()
                _body_cache_bytes = 0
                raise
    return found


def _reset_body_cache() -> None:
    global _body_cache_bytes
    with _body_cache_lock:
        _body_cache.clear()
        _body_cache_bytes = 0


def overlap(body: str, query: str) -> int:
    """How many distinct content tokens the fact body shares with the query."""
    cues = _query_tokens(query)
    return len(_body_tokens(body) & cues) if cues else 0


_SPAN = re.compile(r"\S+")


def best_window(body: str, query: str, limit: int) -> tuple[int, int]:
    """The UTF-8 byte offsets of the window of ``body`` that best matches
    ``query``, at most ``limit`` bytes long.

    A window is a run of whole whitespace-separated words, so it never splits
    a word or a UTF-8 sequence. Its score is how many distinct content tokens
    of the query it contains, by the same rule as ``overlap``; the earliest
    window wins a tie, so a body with no query token yields its opening words.
    Content tokens never span whitespace, so each word's tokens are found once
    and a window's tokens are the union of its words'. The distinct count is
    kept as words enter and leave the window, so the work is linear in the
    words of the body and their matched tokens.

    A word longer than ``limit`` belongs to no window. Only when no word fits
    at all does a cut fall inside a word: the body's first word, cut at the
    last character boundary within ``limit`` bytes. A body of whitespace only
    yields its opening bytes, cut the same way. Deterministic for equal input.
    """
    encoded = body.encode("utf-8")
    if len(encoded) <= limit:
        return 0, len(encoded)
    cues = _query_tokens(query)
    # Byte offsets of each word, accumulated over the text between words.
    spans: list[tuple[int, int]] = []
    matched: list[frozenset[str]] = []
    seen: dict[str, frozenset[str]] = {}
    cursor_char = cursor_byte = 0
    for match in _SPAN.finditer(body):
        word = match.group()
        start = cursor_byte + len(body[cursor_char : match.start()].encode("utf-8"))
        end = start + len(word.encode("utf-8"))
        cursor_char, cursor_byte = match.end(), end
        spans.append((start, end))
        if not cues:
            matched.append(frozenset())
            continue
        found = seen.get(word)
        if found is None:
            found = seen[word] = tokens(word) & cues
        matched.append(found)
    best: tuple[int, int, int] | None = None
    counts: dict[str, int] = {}
    distinct = 0
    j = 0  # One past the last word in the current window.
    for i, (start, _) in enumerate(spans):
        if j <= i:
            # An empty window: the previous one, if any, has fully left.
            j = i
            if spans[i][1] - start > limit:
                continue
        while j < len(spans) and spans[j][1] - start <= limit:
            for token in matched[j]:
                counts[token] = counts.get(token, 0) + 1
                distinct += counts[token] == 1
            j += 1
        if best is None or distinct > best[0]:
            best = (distinct, start, spans[j - 1][1])
        for token in matched[i]:
            counts[token] -= 1
            distinct -= counts[token] == 0
    if best is not None:
        return best[1], best[2]
    # No word fits: the first word's opening characters, or for a body of
    # whitespace only its opening bytes.
    start = spans[0][0] if spans else 0
    return start, _boundary(encoded, start, limit)


# Brackets, quotes and emphasis that may stand around a word.
_OPENERS = "([{\"'«„“‘*_"
_CLOSERS = ")]}\"'»“”’*_"
# A shorter word before a full stop, as in "Dr.", "z. B." and "25.", ends no
# sentence.
_SENTENCE_WORD = 4
_LINE_MARKS = tuple("-*#>|")
_ESCAPED = re.compile(r'[\x00-\x1f"\\]')


def _boundary_between(word: str, gap: str, following: str) -> bool:
    """Whether a sentence, paragraph or marked line ends after ``word``. An
    ordinary line break does not count, because prose can be wrapped, nor does
    a semicolon, because the clause after it can take back the one before."""
    lines = gap.count("\n")
    if lines > 1 or (lines and following.startswith(_LINE_MARKS)):
        return True
    if following[0].islower() or following[0].isdecimal():
        return False
    word = word.rstrip(_CLOSERS)
    if word.endswith("."):
        stem = word[:-1].rstrip(_CLOSERS).lstrip(_OPENERS)
        return len(stem) >= _SENTENCE_WORD
    return word.endswith(("!", "?"))


def _json_bytes(text: str) -> int:
    """The bytes ``text`` takes inside a canonical JSON string."""
    if not _ESCAPED.search(text):
        return len(text.encode("utf-8"))
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2


def settle_window(body: str, query: str, start: int, end: int) -> tuple[int, int]:
    """The window ``best_window`` chose, with its edges moved to boundaries
    (``_boundary_between``) where one is near.

    From a given start the end takes in the words that fit the window's length
    and JSON size, then moves back to the last boundary within a quarter of the
    window's length. The start moves forward, by at most the same quarter, to
    the first boundary from which the end finds one too, or else to the first
    boundary; its own place counts if it is one, and a start at the body's
    first word stays. An edge without such a boundary stays between words.

    The result holds every content token of the query that the window holds,
    and is never longer nor larger as canonical JSON, so a hit that fits with
    the window fits with this. A window cut inside a word, or of whitespace
    only, is returned unchanged. The words read are those of the window, a
    quarter more and one on each side."""
    before = body.encode("utf-8")[:start].decode("utf-8")
    slack = (end - start) // 4
    # Per word: its byte offsets, the JSON bytes from the window's start to
    # each of its ends, and whether a boundary precedes it.
    spans: list[tuple[int, int]] = []
    costs: list[tuple[int, int]] = []
    opens: list[bool] = []
    words: list[str] = []
    preceding = before.split()[-1:]
    gap = before[len(before.rstrip()) :]
    position, cost, cursor = start, 0, len(before)
    for match in _SPAN.finditer(body, cursor):
        word = match.group()
        between = body[cursor : match.start()]
        gap += between
        opens.append(not preceding or _boundary_between(preceding[0], gap, word))
        position += len(between.encode("utf-8"))
        cost += _json_bytes(between)
        if position > end + slack:
            break
        word_start, word_cost = position, cost
        position += len(word.encode("utf-8"))
        cost += _json_bytes(word)
        spans.append((word_start, position))
        costs.append((word_cost, cost))
        words.append(word)
        preceding, gap, cursor = [word], "", match.end()
    else:
        opens.append(True)  # The end of the body.
    count = sum(span[1] <= end for span in spans)
    if not count:
        return start, end
    # The last word at or before each one that a boundary follows.
    closing: list[int] = []
    for i in range(len(spans)):
        closing.append(i if opens[i + 1] else closing[-1] if closing else -1)
    # For each word of the window, the last word needed to hold its content
    # tokens again once it is dropped; none if one of them would be lost.
    cues = _query_tokens(query)
    nearest: dict[str, int] = {}
    again: list[int | None] = []
    for i in reversed(range(count)):
        held = tokens(words[i]) & cues if cues else frozenset[str]()
        again.append(
            max((nearest[t] for t in held), default=0)
            if held <= nearest.keys()
            else None
        )
        nearest.update(dict.fromkeys(held, i))
    again.reverse()
    needed = max(nearest.values(), default=0)
    reach = count - 1
    settled: tuple[int, int] | None = None
    opened = False
    for i in range(count):
        opening, base = spans[i][0], costs[i][0]
        if i and opening > start + slack:
            break
        if opens[i] or i == 0:
            while (
                reach + 1 < len(spans)
                and spans[reach + 1][1] - opening <= end - start
                and costs[reach + 1][1] - base + len(f"{opening}{spans[reach + 1][1]}")
                <= costs[count - 1][1] + len(f"{start}{end}")
            ):
                reach += 1
            last = closing[reach]
            near = last >= max(needed, i) and spans[last][1] >= spans[reach][1] - slack
            found = opening, spans[last if near else reach][1]
            if opens[i] and near:
                return found
            if settled is None or not opened:
                settled, opened = found, opens[i]
        following = again[i]
        if following is None or not before.strip():
            break
        needed = max(needed, following)
    assert settled is not None
    return settled


_GAP = re.compile(r"\s+")


def shortest_window(body: str, limit: int) -> int:
    """A lower bound, in bytes, on ``best_window`` of a body longer than
    ``limit``, whatever the query, without a search.

    The chosen window ends where the next gap and word do not fit, starts
    where the word and gap before it do not, or holds every word: a later
    window that also reaches the last word is part of an earlier one and
    never beats it. So it is short of ``limit`` by less than one gap and one
    word, or is the body without its outer whitespace. A cut inside a word or
    whitespace is short of ``limit`` by at most 3 bytes, the rest of a UTF-8
    sequence."""
    inner = body.strip()
    if not inner:
        return limit - 3
    # A character is one byte in ASCII text and at most four in any other.
    width = 1 if inner.isascii() else 4
    word = max(map(len, inner.split()))
    gap = max(map(len, _GAP.findall(inner)), default=0)
    return max(0, min(len(inner), limit - max((word + gap) * width, 3)))


def _boundary(encoded: bytes, start: int, limit: int) -> int:
    """The largest end at most ``start + limit`` not inside a UTF-8 sequence."""
    end = min(len(encoded), start + limit)
    while end > start and end < len(encoded) and (encoded[end] & 0xC0) == 0x80:
        end -= 1
    return end


# v0.11.6's word: a run of Unicode word characters, underscore included.
_RAW_WORD = re.compile(r"\w+")


def words(text: str) -> frozenset[str]:
    """The distinct raw words of a query or a fact body, as v0.11.6 split them."""
    return frozenset(_RAW_WORD.findall(text.casefold()))
