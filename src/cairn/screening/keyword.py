"""A near-linear stand-in for ``detect-secrets``' KeywordDetector.

KeywordDetector asks whether any of five regular expressions finds a match in a
line; for the file type Cairn's constant filename selects, the five are its
``QUOTES_REQUIRED_DENYLIST_REGEX_TO_GROUP`` family. Python's engine runs them in
time quadratic in the line: each one starts at every keyword and at every quote,
and from each start it rereads the same word run or the same quoted stretch.
A line of nothing but repeated keywords took over ten seconds at 8 KiB and
about eleven minutes at 64 KiB, with the interpreter lock held throughout.

``contains_keyword_secret`` answers the same yes-or-no question and reads each
word run and each quoted stretch once. Each candidate quote costs a constant
number of binary searches over sorted position lists, so the worst case is
n log n in the line's length rather than n, and never quadratic. It relies on
four facts about the five patterns, each of which the tests check against the
patterns themselves:

* A keyword is made of word characters, and each of four patterns follows it
  with ``\\w*`` and then something that may extend past the word run. In three
  of them that next piece starts with a character that is not a word
  character, so it can only start where the run ends. In the semicolon pattern
  it is up to fifty non-space characters, which may include word characters;
  but letting ``\\w*`` take the rest of the run only shortens that filler, so
  starting it at the run end loses no match. Either way a match exists for
  some keyword in a word run exactly when one exists for the first, and each
  run is examined once, at its end.
* A quoted value opens with a quote, starts with a word character, contains no
  vertical tab, single quote or double quote, and ends with neither a comma
  nor a backtick before the closing quote, which repeats the opening one.
  Inside single or double quotes the closing quote is therefore the next stop
  character; inside backticks it is any later backtick before the next stop
  whose predecessor is not a comma or a backtick. Sorted positions of those
  characters answer both with a binary search instead of a rescan.
* The comparison pattern (a quoted value, then ``==`` or similar, then a word
  containing a keyword) is the only one that starts at a quote, and it is
  case-sensitive where the other four ignore case. It is checked from the
  comparison backwards, so each comparison operator is read once.
* Nothing in the patterns looks behind a match or anchors to the line, so a
  keyword search may start partway through the line.

The keyword list is restated as literals, as P-25 does for detector settings;
a test compares it with the installed distribution, and another pins the five
upstream patterns verbatim, so an upstream change fails CI rather than leaving
this module answering a different question from the one the policy names.
"""

import re
from bisect import bisect_left

# detect-secrets 1.5.0, ``detect_secrets.plugins.keyword.DENYLIST``.
KEYWORDS: tuple[str, ...] = (
    "api_?key",
    "auth_?key",
    "service_?key",
    "account_?key",
    "db_?key",
    "database_?key",
    "priv_?key",
    "private_?key",
    "client_?key",
    "db_?pass",
    "database_?pass",
    "key_?pass",
    "password",
    "passwd",
    "pwd",
    "secret",
    "contraseña",
    "contrasena",
)

_KEYWORD = "(?:" + "|".join(KEYWORDS) + ")"
_ANY_CASE_KEYWORD = re.compile(_KEYWORD, re.IGNORECASE)
_EXACT_CASE_KEYWORD = re.compile(_KEYWORD)

_WORD = re.compile(r"\w")
_WORD_TAIL = re.compile(r"\w*")
_SPACES = re.compile(r"\s*")
# The semicolon pattern allows up to fifty non-space characters between the
# word run and the opening quote. One more is read to tell "fifty and then a
# space" from "more than fifty".
_NEAR_NON_SPACES = re.compile(r"\S{0,51}")
_QUOTE_CHAR = re.compile(r"['\"`]")
_EQUALS_UP_TO_FOUR = re.compile(r"={0,4}")

# A quoted value may not contain these; for single and double quotes the
# closing quote is the first of them after the opening one.
_STOP = re.compile(r"[\v'\"]")
# A backtick that can open a value: the value starts with a word character.
_TICK_OPENER = re.compile(r"`(?=\w)")
# A backtick that can close a value: the last character of the value is
# neither a comma nor a backtick, and is not a stop character either.
_TICK_CLOSER = re.compile(r"(?<=[^\v,'\"`])`")
_TICK_CLOSER_THEN_SEMICOLON = re.compile(r"(?<=[^\v,'\"`])`(?=;)")
# The comparison pattern from its closing quote up to the word that must hold
# a keyword. Two or three of ``!`` and ``=`` exactly, since a fourth is
# neither a space nor a word character.
_COMPARISON = re.compile(r"['\"`]\s*[!=]{2,3}\s*(?=\w)")

_CLOSING_CHARACTERS = "]'\""
_QUOTES = "'\"`"


class _Quotes:
    """Sorted positions of the characters that decide where a value closes."""

    def __init__(self, line: str) -> None:
        self.line = line
        self.stops = [match.start() for match in _STOP.finditer(line)]
        self.tick_openers = [match.start() for match in _TICK_OPENER.finditer(line)]
        self.tick_closers = [match.start() for match in _TICK_CLOSER.finditer(line)]
        self.tick_closers_then_semicolon = [
            match.start() for match in _TICK_CLOSER_THEN_SEMICOLON.finditer(line)
        ]

    def _stop_at_or_after(self, index: int) -> int:
        at = bisect_left(self.stops, index)
        return self.stops[at] if at < len(self.stops) else len(self.line)

    def _stop_before(self, index: int) -> int:
        at = bisect_left(self.stops, index)
        return self.stops[at - 1] if at > 0 else -1

    def opens_value(self, opening: int, *, then_semicolon: bool) -> bool:
        """Whether a quoted value opens at ``opening`` and closes validly."""
        line = self.line
        if opening >= len(line) or line[opening] not in _QUOTES:
            return False
        if _WORD.match(line, opening + 1) is None:
            return False
        stop = self._stop_at_or_after(opening + 1)
        quote = line[opening]
        if quote != "`":
            # The value cannot contain the closing quote, so it closes at the
            # first stop character or not at all.
            return (
                stop < len(line)
                and line[stop] == quote
                and line[stop - 1] not in ",`"
                and (not then_semicolon or line.startswith(";", stop + 1))
            )
        closers = (
            self.tick_closers_then_semicolon if then_semicolon else self.tick_closers
        )
        at = bisect_left(closers, opening + 2)
        return at < len(closers) and closers[at] < stop

    def closes_value(self, closing: int) -> bool:
        """Whether some quoted value closes validly at ``closing``."""
        line = self.line
        quote = line[closing]
        previous_stop = self._stop_before(closing)
        if quote != "`":
            # The opening quote is the stop character just before.
            return (
                previous_stop >= 0
                and line[previous_stop] == quote
                and _WORD.match(line, previous_stop + 1) is not None
                and line[closing - 1] not in ",`"
            )
        if closing == 0 or line[closing - 1] in "\v,'\"`":
            return False
        at = bisect_left(self.tick_openers, previous_stop + 1)
        return at < len(self.tick_openers) and self.tick_openers[at] <= closing - 2


def _skip_spaces(line: str, index: int) -> int:
    match = _SPACES.match(line, index)
    return match.end() if match is not None else index


def _assignment_follows(line: str, run_end: int, quotes: _Quotes) -> bool:
    """Whether one of the four keyword-first patterns continues at ``run_end``."""
    for closing_count in range(3):
        if closing_count and (
            run_end + closing_count > len(line)
            or line[run_end + closing_count - 1] not in _CLOSING_CHARACTERS
        ):
            break
        after_closing = run_end + closing_count
        # ``password: "value"``
        if line.startswith(":", after_closing):
            opening = _skip_spaces(line, after_closing + 1)
            if quotes.opens_value(opening, then_semicolon=False):
                return True
        operator = _skip_spaces(line, after_closing)
        if line.startswith("=", operator):
            # ``password == "value"``: one to three equals signs, all of them.
            equals = _EQUALS_UP_TO_FOUR.match(line, operator)
            if equals is not None and equals.end() - operator <= 3:
                opening = _skip_spaces(line, equals.end())
                if quotes.opens_value(opening, then_semicolon=False):
                    return True
            # ``password => "value"``: an equals sign and an optional arrow.
            arrow_end = operator + (2 if line.startswith(">", operator + 1) else 1)
            opening = _skip_spaces(line, arrow_end)
            if quotes.opens_value(opening, then_semicolon=False):
                return True
        elif line.startswith("!=", operator):
            # ``password != "value"`` or ``!==``.
            equals = _EQUALS_UP_TO_FOUR.match(line, operator + 1)
            if equals is not None and equals.end() - (operator + 1) <= 2:
                opening = _skip_spaces(line, equals.end())
                if quotes.opens_value(opening, then_semicolon=False):
                    return True
    # ``password_field = "value";``: up to fifty non-space characters, any
    # spaces, then a quoted value followed by a semicolon.
    near = _NEAR_NON_SPACES.match(line, run_end)
    near_end = near.end() if near is not None else run_end
    reach = min(near_end, run_end + 51)
    for quote in _QUOTE_CHAR.finditer(line, run_end, reach):
        if quote.start() - run_end <= 50 and quotes.opens_value(
            quote.start(), then_semicolon=True
        ):
            return True
    if near_end - run_end <= 50:
        opening = _skip_spaces(line, near_end)
        if opening > near_end and quotes.opens_value(opening, then_semicolon=True):
            return True
    return False


def _keyword_first(line: str, quotes: _Quotes) -> bool:
    position = 0
    while (keyword := _ANY_CASE_KEYWORD.search(line, position)) is not None:
        tail = _WORD_TAIL.match(line, keyword.end())
        run_end = tail.end() if tail is not None else keyword.end()
        if _assignment_follows(line, run_end, quotes):
            return True
        # Every other keyword in this run would reach the same run end.
        position = run_end
    return False


def _compared(line: str, quotes: _Quotes) -> bool:
    # ``"value" == my_password``: case-sensitive, unlike the other four.
    for comparison in _COMPARISON.finditer(line):
        word_start = comparison.end()
        tail = _WORD_TAIL.match(line, word_start)
        word_end = tail.end() if tail is not None else word_start
        if _EXACT_CASE_KEYWORD.search(line, word_start, word_end) is None:
            continue
        if quotes.closes_value(comparison.start()):
            return True
    return False


def contains_keyword_secret(line: str) -> bool:
    """Whether KeywordDetector's default patterns find a match in ``line``."""
    # Every pattern needs a keyword; most text has none and stops here.
    if _ANY_CASE_KEYWORD.search(line) is None:
        return False
    quotes = _Quotes(line)
    return _keyword_first(line, quotes) or _compared(line, quotes)
