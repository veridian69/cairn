"""The credential-uri rule is linear in the text and kept its match set.

The pattern was rewritten because the plain form was quadratic on an unbroken
run that contains a letter: 65536 letters, the size of the largest fact body,
took about ten seconds, and the regex engine holds the interpreter lock
throughout. The rewrite must match exactly the same texts, so the plain form
is kept here as the oracle and compared on hand-written boundary cases and on
seeded random strings built around the URI shape.
"""

import random
import re
import string
import time
import tracemalloc

import pytest

from cairn.screening import SecretScreen, policy

# The pattern as it stood before the rewrite, verbatim. It is the definition
# of the rule's match set, not a second implementation to keep in step.
_PLAIN_CREDENTIAL_URI = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/?#@]+(?::|%3A)[^\s/?#@]+@",
    re.IGNORECASE,
)

_LONG = 5000
_BOUNDARY_CASES = (
    "x://u:p@h",
    "1https://u:p@h",
    "-x://u:p@h",
    "+.-x://u:p@h",
    "a.b+c-d://u:p@h",
    "X://U:P@H",
    "\nx://u:p@h",
    "\u00e9x://u:p@h",
    "\u00e9\u00e9x://u:p@h",
    # The four non-ASCII characters [A-Za-z] matches under IGNORECASE.
    "\u0130://u:p@h",
    "\u0131://u:p@h",
    "1\u017f://u:p@h",
    "\u212a://u:p@h",
    "://u:p@h",
    " ://u:p@h",
    "1://u:p@h",
    "+.-://u:p@h",
    "x:/u:p@h",
    "a://b://u:p@h",
    "x://y://u:p@h",
    "x://u:p@hx://v:q@h",
    "x://u%3Ap@h",
    "x://u%3ap@h",
    "x://u:p:q@h",
    "x://u:@h",
    "x://:p@h",
    "x://u@h",
    "x://%3Ap@h",
    "x://%3A%3Ap@h",
    "x://%3Ap:q@h",
    "x://u%%3Ap@h",
    "x://u%3A@h",
    "x://u%3A%3A@h",
    "x://u%3A:@h",
    "x://u:%3A@h",
    "x://u%3@h",
    "x://u/p:q@h",
    "x://u?p:q@h",
    "x://u#p:q@h",
    "x://u:p/q@h",
    "x://u:p\n@h",
    "x://u:p @h",
    "x://u:p\u2028@h",
    "x://u:p\u00a0@h",
    "x://u:p",
    "a" * _LONG + "://u:p@h",
    "1" * _LONG + "x://u:p@h",
    "1" * _LONG + "://u:p@h",
    "a" * _LONG + "\u00e9" * _LONG + "x://u:p@h",
    "x://u:p@h" + "a" * _LONG,
    "x://" + "u" * _LONG + ":p@h",
    "x://u:" + "p" * _LONG + "@h",
    "x://" + "u%3A" * _LONG + "@h",
    "x://u" + "%3A" * _LONG + "@",
    "x://u" + "%3A" * _LONG,
    "",
    "://",
)

_TOKENS = (
    *"abxhAH19:/?#@%3+.- \n\t",
    *("\u00e9", "\u0131", "\u017f", "\u2028", "\u00a0"),
    *("://", "%3A", "%3a", "%3", "-x", "1h", "//"),
)
_POSITIVES = tuple(
    case
    for case in _BOUNDARY_CASES
    if len(case) < 20 and _PLAIN_CREDENTIAL_URI.search(case)
)


def _near_misses(count: int) -> list[str]:
    # One to three random edits of a known positive, so that most strings sit
    # on the boundary of the match set rather than far from it.
    rng = random.Random(20261127)
    texts = []
    for _ in range(count):
        text = list(rng.choice(_POSITIVES))
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(text) + 1)
            roll = rng.random()
            if roll < 0.4 or not text:
                text.insert(at, rng.choice(_TOKENS))
            elif roll < 0.7:
                del text[min(at, len(text) - 1)]
            else:
                text[min(at, len(text) - 1)] = rng.choice(_TOKENS)
        texts.append("".join(text))
    return texts


@pytest.mark.parametrize("text", _BOUNDARY_CASES, ids=range(len(_BOUNDARY_CASES)))
def test_credential_uri_matches_what_the_plain_pattern_matched(text: str) -> None:
    expected = _PLAIN_CREDENTIAL_URI.search(text) is not None
    assert policy._contains_credential_uri(text) is expected


def test_credential_uri_agrees_with_the_plain_pattern_near_its_boundary() -> None:
    texts = _near_misses(4000)
    disagreements = [
        text
        for text in texts
        if policy._contains_credential_uri(text)
        != (_PLAIN_CREDENTIAL_URI.search(text) is not None)
    ]
    positives = sum(_PLAIN_CREDENTIAL_URI.search(text) is not None for text in texts)
    # Both verdicts must be well represented, or the comparison proves little.
    assert 0.1 * len(texts) < positives < 0.9 * len(texts)
    assert disagreements == []


_N = 65536
_ALPHANUMERIC = "".join(
    random.Random(65536).choices(string.ascii_letters + string.digits, k=_N)
)
_LONG_INPUTS = {
    "letters": "a" * _N,
    "digits": "1" * _N,
    "alphanumerics": _ALPHANUMERIC,
    "uri-without-delimiter": "a://" + "b" * _N,
    "uri-many-colons": "a://" + "b:" * (_N // 2),
    "uri-many-encoded-colons": "a://b" + "%3A" * (_N // 3),
    "uri-many-lower-case-encoded-colons": "a://b" + "%3a" * (_N // 3),
    "uri-percent-username": "a://" + "%" * _N,
    "letter-colon": "a:" * (_N // 2),
    "letter-dot": "a." * (_N // 2),
    "words": "word " * (_N // 5),
    "non-ascii-letters": "\u00e9" * _N,
}


@pytest.mark.parametrize("field_path", ["facts[0].body", policy.EVIDENCE_PAYLOAD_FIELD])
@pytest.mark.parametrize("name", sorted(_LONG_INPUTS))
def test_screening_a_largest_body_takes_well_under_a_second(
    name: str, field_path: str
) -> None:
    # A quadratic rule takes seconds here, so a second is a wide margin for
    # a loaded machine and still fails on the regression.
    text = _LONG_INPUTS[name]
    start = time.perf_counter()
    SecretScreen().screen(field_path, text)
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("text", list(_LONG_INPUTS.values()), ids=list(_LONG_INPUTS))
def test_credential_uri_alone_is_linear_on_every_long_input(text: str) -> None:
    start = time.perf_counter()
    policy._contains_credential_uri(text)
    assert time.perf_counter() - start < 0.25


@pytest.mark.parametrize("unit", ["b", "%"])
def test_a_long_username_costs_no_memory_per_character(unit: str) -> None:
    # Without the possessive loop the engine kept a frame for every character
    # of the username, about nine megabytes for this text.
    text = "a://" + unit * _N
    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before, _ = tracemalloc.get_traced_memory()
        policy._contains_credential_uri(text)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not already_tracing:
            tracemalloc.stop()
    assert peak - before < 1 << 20
