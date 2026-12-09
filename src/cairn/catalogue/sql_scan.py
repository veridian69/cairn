"""The lexical scanner for the SQL text Cairn writes above the seam.

Three uses, all lexical and none a parser (plan slice 3, Task C1 Step 1 and
the PR C addendum, round 1 answer 2):

* ``pieces`` splits a text into code, string literals, quoted identifiers,
  line comments, nested block comments and dollar-quoted strings, as
  PostgreSQL reads them with ``standard_conforming_strings`` on;
* ``to_pyformat`` and ``to_numbered`` rewrite each bare ``?``, a ``?`` in
  code, as a driver or server placeholder; ``to_pyformat`` also doubles
  every ``%``, which the driver would otherwise read as a placeholder;
* ``normalise`` folds the token sequence ``IN ( ? , ? … )`` in code, and
  nothing else, into a list marker. The result is a ``Shape``: the text's
  segments with the lists between them, a structure no SQL text can
  equal, and the lists' lengths.

The scanner reads token boundaries as the server does, by the rules the
migration splitter settled (``pg_migration.split_statements``), and refuses,
rather than handles, every form on which the two could disagree. Each rule
is an explicit ASCII one: the server's whitespace is the six characters of
``WHITESPACE``, and no Unicode-aware method or class classifies the text.
A ``--`` comment ends at a line feed or a carriage return. ``SqlScanError``
is raised for an unterminated literal, quoted identifier, comment or dollar
quote; for a string literal continued across a line break (which the
server joins into one literal); for ``U&''`` and ``U&""`` (decoded after
the scanner); for any non-ASCII character outside a string literal, quoted
identifier, dollar quote or comment; for any control character other than
tab, line feed and carriage return; for a carriage return not immediately
followed by a line feed in code or in a comment, because PostgreSQL ends a
``--`` comment there and SQLite does not, so a SQLite capture would not
have exercised what PostgreSQL reads; and for a ``;`` in code, because a
store sends exactly one statement. A caller that looks a shape up treats a
refused text as a shape that is not registered.

These lexical rules duplicate those of ``pg_migration``'s splitter
(``split_statements``); sharing one implementation is follow-up work.

The fold matches ``IN``, ``(``, ``?``, ``,`` and ``)`` with only the
server's whitespace between them, inside one code piece: a comment or a
literal anywhere in the sequence stops the fold, so the list stays text
and the shape is one no store registers.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

PieceKind = Literal[
    "code", "string", "quoted", "line_comment", "block_comment", "dollar"
]

# The server's whitespace (scan.l ``space``), and only those six.
WHITESPACE = frozenset(" \t\n\r\f\v")
_NEWLINES = "\n\r"
# Every C0 and C1 control character and DEL, except tab, LF and CR, as the
# migration splitter refuses them.
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# A carriage return that is not the first half of CRLF.
_BARE_CR = re.compile("\r(?!\n)")
_CR_CHECKED = frozenset({"code", "line_comment", "block_comment"})
# PostgreSQL's identifier characters: ASCII letters, digits, underscore and
# every non-ASCII character; '$' continues an identifier but cannot start
# one. A word holding a non-ASCII character is refused.
_IDENT_START = r"A-Za-z_\u0080-\U0010ffff"
_IDENT_CONT = _IDENT_START + r"0-9$"
_WORD = re.compile(f"[{_IDENT_START}][{_IDENT_CONT}]*")
# A number with whatever identifier characters the server would read as
# trailing junk: one token either way, never a string prefix.
_NUMBER = re.compile(f"[0-9][{_IDENT_CONT}.]*")
_DOLLAR_TAG = re.compile(f"\\$(?:[{_IDENT_START}][{_IDENT_START}0-9]*)?\\$")
# The prefixes of a string literal (scan.l): E'' takes backslash escapes;
# B'' and X'' end at the first quote; N'' is standard.
_STRING_PREFIXES = {"e": "escape", "b": "bits", "x": "bits", "n": "standard"}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_SPACE = "[ \t\n\r\f\v]*"
_IN_LIST = re.compile(
    rf"(?<![A-Za-z0-9_$\u0080-\U0010ffff])[Ii][Nn](?![A-Za-z0-9_$\u0080-\U0010ffff])"
    rf"({_SPACE})(\({_SPACE}\?(?:{_SPACE},{_SPACE}\?)*{_SPACE}\))"
)


class SqlScanError(ValueError):
    """The text is not one the scanner reads as the server does: an
    unterminated piece, or a form it refuses (see the module docstring)."""


@dataclass(frozen=True, slots=True)
class Piece:
    kind: PieceKind
    text: str


def pieces(sql: str) -> tuple[Piece, ...]:
    """The text, split into lexical pieces whose texts join to ``sql``."""
    if _CONTROL.search(sql):
        raise SqlScanError("a control character")
    found: list[Piece] = []
    code_start = 0
    index, length = 0, len(sql)

    def flush(until: int) -> None:
        if until > code_start:
            found.append(Piece("code", sql[code_start:until]))

    while index < length:
        character = sql[index]
        start = index
        kind: PieceKind | None = None
        if character in WHITESPACE:
            index += 1
            continue
        if sql.startswith("--", index):
            index = _line_comment_end(sql, index)
            kind = "line_comment"
        elif sql.startswith("/*", index):
            index = _block_comment_end(sql, index)
            kind = "block_comment"
        elif character == "'":
            index = _quoted_end(sql, index, "'", mode="standard")
            _refuse_continuation(sql, index)
            kind = "string"
        elif character == '"':
            index = _quoted_end(sql, index, '"', mode="standard")
            kind = "quoted"
        elif character == "$":
            tag = _DOLLAR_TAG.match(sql, index)
            if tag is None:
                index += 1
                continue
            if not tag[0].isascii():
                raise SqlScanError("a non-ASCII dollar tag")
            close = sql.find(tag[0], tag.end())
            if close < 0:
                raise SqlScanError("unterminated dollar quote")
            index = close + len(tag[0])
            kind = "dollar"
        elif character == ";":
            raise SqlScanError("a ';' in code: a store sends one statement")
        elif (word := _WORD.match(sql, index)) is not None:
            if not word[0].isascii():
                raise SqlScanError("a non-ASCII character in code")
            index = word.end()
            folded = word[0].translate(_ASCII_LOWER)
            if folded == "u" and sql.startswith(("&'", '&"'), index):
                raise SqlScanError("a Unicode-escaped literal or identifier")
            if folded not in _STRING_PREFIXES or not sql.startswith("'", index):
                continue
            index = _quoted_end(sql, index, "'", mode=_STRING_PREFIXES[folded])
            _refuse_continuation(sql, index)
            kind = "string"
        elif (number := _NUMBER.match(sql, index)) is not None:
            if not number[0].isascii():
                raise SqlScanError("a non-ASCII character in code")
            index = number.end()
            continue
        elif not character.isascii():
            raise SqlScanError("a non-ASCII character in code")
        else:
            index += 1
            continue
        flush(start)
        found.append(Piece(kind, sql[start:index]))
        code_start = index
    flush(length)
    # A line comment stops before its line break, so a CRLF is never split
    # between two pieces: each piece can be checked alone.
    if any(p.kind in _CR_CHECKED and _BARE_CR.search(p.text) for p in found):
        raise SqlScanError("a carriage return not followed by a line feed")
    return tuple(found)


def _line_comment_end(sql: str, index: int) -> int:
    """The offset of the line feed or carriage return that ends the line
    comment at ``index`` (scan.l: ``non_newline [^\\n\\r]``); the line
    break itself is code."""
    while index < len(sql) and sql[index] not in _NEWLINES:
        index += 1
    return index


def _refuse_continuation(sql: str, index: int) -> None:
    """Refuses a string literal ending at ``index`` that the next line
    continues: whitespace and comments holding a line break, then a quote,
    which the server reads as one literal in the first one's mode."""
    broken = False
    length = len(sql)
    while index < length:
        if sql[index] in WHITESPACE:
            broken = broken or sql[index] in _NEWLINES
            index += 1
        elif sql.startswith("--", index):
            index = _line_comment_end(sql, index)
            broken = True
        elif sql.startswith("/*", index):
            end = _block_comment_end(sql, index)
            broken = broken or any(c in _NEWLINES for c in sql[index:end])
            index = end
        else:
            break
    if broken and sql.startswith("'", index):
        raise SqlScanError("a string literal continued on another line")


def _quoted_end(sql: str, index: int, quote: str, *, mode: str) -> int:
    """The offset after the closing ``quote`` of the quoted text opening at
    ``index``. In ``standard`` and ``escape`` mode a doubled quote stands
    for itself; in ``escape`` mode a backslash also escapes the next
    character; in ``bits`` mode the first quote closes."""
    index += 1
    while index < len(sql):
        character = sql[index]
        if mode == "escape" and character == "\\":
            index += 2
        elif character == quote:
            if mode != "bits" and sql.startswith(quote, index + 1):
                index += 2
            else:
                return index + 1
        else:
            index += 1
    raise SqlScanError("unterminated string or quoted identifier")


def _block_comment_end(sql: str, index: int) -> int:
    depth = 0
    while index < len(sql):
        if sql.startswith("/*", index):
            depth += 1
            index += 2
        elif sql.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index
        else:
            index += 1
    raise SqlScanError("unterminated block comment")


def placeholder_count(sql: str) -> int:
    """The bare ``?`` in ``sql``."""
    return sum(p.text.count("?") for p in pieces(sql) if p.kind == "code")


def to_pyformat(sql: str) -> str:
    """Each bare ``?`` as ``%s`` and every ``%`` doubled, inside literals and
    comments too, because the driver reads the whole text for ``%``."""
    return "".join(
        p.text.replace("%", "%%").replace("?", "%s")
        if p.kind == "code"
        else p.text.replace("%", "%%")
        for p in pieces(sql)
    )


def to_numbered(sql: str) -> tuple[str, int]:
    """Each bare ``?`` as ``$1``, ``$2`` … in order, and their count."""
    out: list[str] = []
    count = 0
    for piece in pieces(sql):
        if piece.kind != "code":
            out.append(piece.text)
            continue
        parts = piece.text.split("?")
        out.append(parts[0])
        for part in parts[1:]:
            count += 1
            out.append(f"${count}")
            out.append(part)
    return "".join(out), count


@dataclass(frozen=True, slots=True)
class Shape:
    """A statement with its IN lists folded: ``segments`` are the texts
    around the lists, one more than there are lists. A list stands between
    two segments as a position, not as text."""

    segments: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.segments:
            raise ValueError("a shape has at least one segment")

    @property
    def lists(self) -> int:
        return len(self.segments) - 1

    def render(self, lengths: Sequence[int]) -> str:
        """The text with each list written out at its length."""
        if len(lengths) != self.lists or any(n < 1 for n in lengths):
            raise ValueError("one length of at least 1 for each list")
        out = [self.segments[0]]
        for length, segment in zip(lengths, self.segments[1:], strict=True):
            out.append("(" + ", ".join("?" * length) + ")")
            out.append(segment)
        return "".join(out)


def normalise(sql: str) -> tuple[Shape, tuple[int, ...]]:
    """The shape of ``sql`` and the length of each of its IN lists."""
    segments: list[str] = []
    lengths: list[int] = []
    current: list[str] = []
    for piece in pieces(sql):
        if piece.kind != "code":
            current.append(piece.text)
            continue
        text = piece.text
        position = 0
        for match in _IN_LIST.finditer(text):
            # The segment keeps IN and the whitespace after it; the list
            # from its opening to its closing parenthesis is the marker.
            current.append(text[position : match.start(2)])
            segments.append("".join(current))
            current = []
            lengths.append(match[2].count("?"))
            position = match.end(2)
        current.append(text[position:])
    segments.append("".join(current))
    return Shape(tuple(segments)), tuple(lengths)
