"""Parsed stored descriptors, cached by realm and exact bytes.

Recall reads the descriptors of every fact the caller may read on every
request, and parsing one (``cairn.catalogue.descriptors.parse_stored``: the
JSON, the full shape check and the canonical re-encoding) costs far more
than reading it. This cache follows the body profile cache of
``cairn.authority.recall_pipeline``: keyed by a namespace (the service
passes the realm, as for body profiles) and the stored bytes, holding only
what those bytes determine. A hit returns exactly what a miss computes, so
the cache changes no output; an entry holds no population statistic; and a
caller can obtain an entry only by already holding its bytes, which recall
reads for the allowed set alone. A value that does not parse is never
cached: it is parsed, and refused, every time, as without the cache.
Bounded by a byte charge, least recently used evicted first.
"""

from collections import OrderedDict
from sys import getsizeof
from threading import Lock

from cairn.catalogue.descriptors import MAX_DESCRIPTOR_BYTES, parse_stored

Parsed = tuple[str | None, tuple[str, ...], tuple[str, ...]]

_MAX_BYTES = 16 * 1024 * 1024
_ENTRY_BYTES = 256
_cache: OrderedDict[tuple[str, bytes], tuple[Parsed, int]] = OrderedDict()
_lock = Lock()
_charged = 0


def _charge(raw: bytes, found: Parsed) -> int:
    subject, questions, identifiers = found
    return (
        _ENTRY_BYTES
        + getsizeof(raw)
        + getsizeof(found)
        + getsizeof(questions)
        + getsizeof(identifiers)
        + (getsizeof(subject) if subject is not None else 0)
        + sum(map(getsizeof, questions))
        + sum(map(getsizeof, identifiers))
    )


def parsed(raw: object, namespace: str) -> Parsed | None:
    """``parse_stored(raw)``, from the cache when an entry for ``raw``
    exists under ``namespace``. Only bytes of a legal descriptor length and
    a str namespace are cached; None (refused) is never cached."""
    global _charged
    if (
        type(raw) is not bytes
        or type(namespace) is not str
        or len(raw) > MAX_DESCRIPTOR_BYTES
    ):
        return parse_stored(raw)
    key = (namespace, raw)
    with _lock:
        cached = _cache.get(key)
        if cached is not None:
            try:
                _cache.move_to_end(key)
            except BaseException:
                _cache.clear()
                _charged = 0
                raise
            return cached[0]
    found = parse_stored(raw)
    if found is None:
        return None
    size = _charge(raw, found)
    with _lock:
        if key not in _cache:  # Another thread may have finished.
            try:
                _cache[key] = (found, size)
                _charged += size
                while _charged > _MAX_BYTES:
                    _, (_, freed) = _cache.popitem(last=False)
                    _charged -= freed
            except BaseException:
                _cache.clear()
                _charged = 0
                raise
    return found


def _reset() -> None:
    global _charged
    with _lock:
        _cache.clear()
        _charged = 0
