"""The fold of the Attic's search text on PostgreSQL (slice 5, design note 5,
decision 6; the rule is design note 3, decision 8).

The search text of a payload is ``fold(payload.decode("utf-8",
errors="replace"))``: SQLite's decode boundary (``attic.py``), then this
fold, which does exactly four things, in order:

1. U+0000 becomes U+0020, because PostgreSQL refuses U+0000 in ``text``;
2. NFD;
3. every code point whose canonical combining class is not zero is removed;
4. NFC.

It splits no words and changes nothing else. Pure: it reads and writes
nothing, and only the derived text is folded, never the stored bytes.

Steps 2 and 3 run on fixed-size slices, and step 4 once on the joined
result, so that no normalisation call ever sees a long run of combining
characters: some supported CPython releases (3.14.5 among them) normalise
such a run in quadratic time.
"""

import unicodedata

# Code points per slice for steps 2 and 3. The reviewers measured 1 MiB of
# combining marks of mixed classes on CPython 3.14.5: about 75 ms to fold at
# 256, against about one to four seconds at 4,096.
_CHUNK = 256


def fold(text: str) -> str:
    """The folded search text of ``text``."""
    text = text.replace("\x00", " ")
    if text.isascii():
        # No ASCII character decomposes or combines: steps 2 to 4 change
        # nothing.
        return text
    # Any slice boundary is safe. NFD decomposes each code point on its own
    # and then only reorders runs of non-zero-class code points among
    # themselves; it never moves, joins or splits a class-zero code point.
    # Step 3 then removes every non-zero-class code point, so what is left
    # of a string is what is left of each of its code points, in order,
    # wherever the string is cut.
    kept = "".join(
        character
        for start in range(0, len(text), _CHUNK)
        for character in unicodedata.normalize("NFD", text[start : start + _CHUNK])
        if not unicodedata.combining(character)
    )
    return unicodedata.normalize("NFC", kept)
