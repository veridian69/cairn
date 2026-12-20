"""Fact descriptors (recall v2, slice S2): the one definition of their
bounds and canonical form.

The writer (``cairn.authority.mutations``), the custody verifier and the
memory client all read descriptors through this module, so a value one of
them accepts is a value each of them accepts. Descriptors are search keys a
writer supplies with a fact, not claims, and never part of its body.

A descriptor is one JSON object with at most the three fields below, each
present only when given: ``subject`` (a string), ``questions`` and
``identifiers`` (non-empty arrays of strings). Its canonical form is the
catalogue's canonical JSON: sorted keys, no whitespace, UTF-8, not ASCII
escaped. Absent, null and an empty list all mean "not given"; a descriptor
with no field given is not a descriptor.
"""

import hashlib
import json
import re
from typing import cast

MAX_SUBJECT_BYTES = 160
MAX_QUESTIONS = 5
MIN_QUESTION_BYTES = 8
MAX_QUESTION_BYTES = 200
MAX_IDENTIFIERS = 16
MAX_IDENTIFIER_BYTES = 128
MIN_DESCRIPTOR_BYTES = 2
MAX_DESCRIPTOR_BYTES = 2048
DESCRIPTORS_ABSENT = "descriptors_absent"
FIELDS = frozenset({"subject", "questions", "identifiers"})
# Unicode category Cc, exactly: C0 controls, DEL and C1 controls. One
# search instead of a category lookup per character; a test compares it
# with ``unicodedata.category(char) == "Cc"`` over every code point.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")


def _utf8_length(text: object) -> int | None:
    if type(text) is not str:
        return None
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def document(
    subject: object, questions: object, identifiers: object
) -> dict[str, object]:
    """The canonical object: only the fields given. Values are taken as
    they are; ``shape_failure`` decides whether they are legal."""
    result: dict[str, object] = {}
    if subject is not None:
        result["subject"] = subject
    if questions:
        result["questions"] = (
            list(cast("tuple[object, ...]", questions))
            if type(questions) is tuple
            else questions
        )
    if identifiers:
        result["identifiers"] = (
            list(cast("tuple[object, ...]", identifiers))
            if type(identifiers) is tuple
            else identifiers
        )
    return result


def canonical_bytes(value: dict[str, object]) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def digest(value: bytes) -> str:
    """The lowercase hex SHA-256 the ingest's stored result records for one
    fact's descriptor bytes (``descriptor_sha256``)."""
    return hashlib.sha256(value).hexdigest()


def shape_failure(subject: object, questions: object, identifiers: object) -> bool:
    """True unless the three values are a legal descriptor. Every type is
    checked before anything is measured or iterated. ``questions`` and
    ``identifiers`` are tuples or lists of strings, or None or empty for
    "not given"."""
    if subject is None and not questions and not identifiers:
        return True
    if subject is not None:
        length = _utf8_length(subject)
        if length is None or not 1 <= length <= MAX_SUBJECT_BYTES:
            return True
    for values in (questions, identifiers):
        if values is not None and type(values) not in (tuple, list):
            return True
    asked: tuple[object, ...] = tuple(cast("tuple[object, ...]", questions or ()))
    named: tuple[object, ...] = tuple(cast("tuple[object, ...]", identifiers or ()))
    if len(asked) > MAX_QUESTIONS or len(named) > MAX_IDENTIFIERS:
        return True
    for question in asked:
        length = _utf8_length(question)
        if length is None or not MIN_QUESTION_BYTES <= length <= MAX_QUESTION_BYTES:
            return True
    if len({str(question).casefold() for question in asked}) != len(asked):
        return True
    for identifier in named:
        length = _utf8_length(identifier)
        if (
            length is None
            or not 1 <= length <= MAX_IDENTIFIER_BYTES
            or _CONTROL.search(str(identifier)) is not None
        ):
            return True
    size = len(canonical_bytes(document(subject, asked, named)))
    return not MIN_DESCRIPTOR_BYTES <= size <= MAX_DESCRIPTOR_BYTES


def parse_stored(
    value: object,
) -> tuple[str | None, tuple[str, ...], tuple[str, ...]] | None:
    """A stored descriptor's fields, or None unless ``value`` is exactly the
    canonical bytes of a legal descriptor: no unknown field, no empty list,
    no null, every bound held."""
    if type(value) is not bytes or not (
        MIN_DESCRIPTOR_BYTES <= len(value) <= MAX_DESCRIPTOR_BYTES
    ):
        return None
    try:
        loaded = json.loads(value.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if type(loaded) is not dict or not set(loaded) <= FIELDS:
        return None
    subject = loaded.get("subject")
    questions = loaded.get("questions")
    identifiers = loaded.get("identifiers")
    if "subject" in loaded and subject is None:
        return None
    for key in ("questions", "identifiers"):
        if key in loaded and (type(loaded[key]) is not list or not loaded[key]):
            return None
    if shape_failure(subject, questions, identifiers):
        return None
    if canonical_bytes(document(subject, questions, identifiers)) != value:
        return None
    return (
        subject if type(subject) is str else None,
        tuple(cast("list[str]", questions or [])),
        tuple(cast("list[str]", identifiers or [])),
    )


# Derived descriptors (recall v3, stage 5): written by the offline pass
# ``cairn derive-descriptors`` under a named recipe, each row with one audit
# event that binds it. The recipes a row may name; a later recipe is added
# here and to the pass's registry together.
DERIVED_RECIPES = frozenset({"descriptors/v1"})
DERIVE_ACTION = "derive-descriptors"
DERIVE_REASON = "descriptor_derived"
DERIVED_DIGEST_VERSION = "cairn.derived-descriptor/v1"


def derived_binding(
    fact_id: str, recipe: str, principal_id: str, descriptor: bytes
) -> bytes:
    """The ``command_digest`` of a derivation's audit event: SHA-256 over
    the canonical JSON of the fact, the recipe, the principal and the
    descriptor bytes' SHA-256. The writer records it; the verifier
    recomputes it from the row."""
    document = {
        "version": DERIVED_DIGEST_VERSION,
        "fact_id": fact_id,
        "recipe": recipe,
        "principal_id": principal_id,
        "descriptor_sha256": digest(descriptor),
    }
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).digest()
