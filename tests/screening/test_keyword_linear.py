"""The keyword stand-in answers KeywordDetector's question without quadratic time.

The installed KeywordDetector is the oracle: the stand-in must agree with it on
hand-written boundary cases and on seeded near-misses of known matches, and the
upstream patterns it reasons about are pinned verbatim so that an upstream
change fails here rather than leaving the stand-in answering a different
question.
"""

import random
import time

import pytest
from detect_secrets.plugins import keyword as upstream_keyword
from detect_secrets.plugins.keyword import KeywordDetector
from detect_secrets.util.filetype import determine_file_type

from cairn.screening import upstream
from cairn.screening.keyword import KEYWORDS, contains_keyword_secret

_ORACLE = KeywordDetector()


def _upstream_matches(line: str) -> bool:
    return bool(_ORACLE.analyze_line(filename="cairn", line=line, line_number=1))


_KEYWORD = (
    "(api_?key|auth_?key|service_?key|account_?key|db_?key|database_?key|"
    "priv_?key|private_?key|client_?key|db_?pass|database_?pass|key_?pass|"
    "password|passwd|pwd|secret|contraseña|contrasena)"
)
_VALUE = "((?=[^\\v\\'\\\"]*)(?=\\w+)[^\\v\\'\\\"]*[^\\v,\\'\\\"`])"
_PINNED_PATTERNS = (
    (_KEYWORD + "\\w*([]\\'\"]{0,2})?:(\\s*)([\\'\"`])" + _VALUE + "(\\4)", 34),
    ("([\\'\"`])" + _VALUE + "(\\1)\\s*[!=]{2,3}\\s*\\w*" + _KEYWORD + "\\w*", 32),
    (
        _KEYWORD
        + "\\w*([]\\'\"]{0,2})?\\s*(={1,3}|!==?)\\s*([\\'\"`])"
        + _VALUE
        + "(\\4)",
        34,
    ),
    (_KEYWORD + "\\w*[^\\s]{0,50}?\\s*([\\'\"`])" + _VALUE + "(\\2);", 34),
    (_KEYWORD + "\\w*([]\\'\"]{0,2})?\\s*=>?\\s*([\\'\"`])" + _VALUE + "(\\3)", 34),
)


def test_the_keyword_list_is_the_installed_one() -> None:
    assert KEYWORDS == upstream_keyword.DENYLIST


def test_the_upstream_patterns_are_the_ones_the_stand_in_reasons_about() -> None:
    family = upstream_keyword.REGEX_BY_FILETYPE.get(
        determine_file_type("cairn"),
        upstream_keyword.QUOTES_REQUIRED_DENYLIST_REGEX_TO_GROUP,
    )
    assert family is upstream_keyword.QUOTES_REQUIRED_DENYLIST_REGEX_TO_GROUP
    assert tuple((pattern.pattern, pattern.flags) for pattern in family) == (
        _PINNED_PATTERNS
    )


def test_the_keyword_rule_uses_the_stand_in() -> None:
    rules = dict(upstream.DETECTOR_RULES)
    assert rules["upstream/KeywordDetector"] is upstream._keyword_matches


# Long enough to show the shape, short enough for the quadratic oracle.
_LONG = 300
_BOUNDARY_CASES = (
    'password: "hunter2"',
    "password:'hunter2'",
    "password:`hunter2`",
    'my_password_field: "hunter2"',
    'PASSWORD: "hunter2"',
    'ſecret: "hunter2"',
    'contraseña: "hunter2"',
    'CONTRASEÑA: "hunter2"',
    'api_key]: "hunter2"',
    'api_key\']: "hunter2"',
    'api_key]]]: "hunter2"',
    'password:  \t "hunter2"',
    'password: ",hunter2"',
    'password: "hunter2,"',
    'password: "hunter2`"',
    "password: `hunter2``",
    "password: `a`b`",
    "password: `a,`b`",
    "password: `a,`",
    'password: "a\'b"',
    'password: "a\vb"',
    'password: "a"b"',
    'password = "hunter2"',
    'password === "hunter2"',
    'password ==== "hunter2"',
    'password != "hunter2"',
    'password !== "hunter2"',
    'password !=== "hunter2"',
    'password ! "hunter2"',
    'password => "hunter2"',
    'password =>> "hunter2"',
    'password > "hunter2"',
    'password.value = "hunter2";',
    'password.value = "hunter2"',
    "password" + "x" * 50 + ' "hunter2";',
    "password." + "x" * 49 + ' "hunter2";',
    "password." + "x" * 50 + ' "hunter2";',
    "password." + "x" * 50 + '"hunter2";',
    "password." + "x" * 49 + '"hunter2";',
    "password,`a,`;",
    "password,`a`;",
    '"hunter2" == password',
    '"hunter2" == my_password_field',
    '"hunter2" == PASSWORD',
    '"hunter2"==Password',
    "'hunter2' != secret",
    "`hunter2` === pwd",
    "`a`b` == pwd",
    "`a,` == pwd",
    '"hunter2" ==== password',
    '"hunter2" = password',
    '"hunter2" == .password',
    "password",
    "pwd" * _LONG,
    "pwd:" * _LONG,
    "pwd," + "`a," * _LONG,
    'pwd: "' + "a" * _LONG + '"',
    "pwd: `" + "a`" * _LONG + ",",
    "'a'==" * _LONG + "pwd",
    "`a`==" * _LONG,
    "",
)


@pytest.mark.parametrize("line", _BOUNDARY_CASES, ids=range(len(_BOUNDARY_CASES)))
def test_the_stand_in_matches_what_keyword_detector_matched(line: str) -> None:
    assert contains_keyword_secret(line) is _upstream_matches(line)


_KEYWORD_SPELLINGS: tuple[str, ...] = (
    *("pwd", "PWD", "secret", "ſecret", "password", "api_key"),
    *("apikey", "contraseña", "db_pass", "Secret"),
)
_AFFIXES = ("", "x", "_id", "é", "1")
_SPACES = ("", " ", "\t", " ", "\v")
_BODIES = ("a", "abc", "a,b", "a`b", "a b", "a,", "a`", "x:y", "a'b", 'a"b')
_EDITS = (*"ab1_é:=!>]'\"`,; \t\v.()", "pwd")


def _near_misses(count: int) -> list[str]:
    # A known shape for each of the five patterns, then up to three random
    # edits, so that most lines sit on the boundary of the match set.
    rng = random.Random(20261127)

    def value() -> str:
        quote = rng.choice("'\"`")
        return quote + "".join(rng.choices(_BODIES, k=rng.randint(1, 3))) + quote

    lines = []
    for _ in range(count):
        word = (
            rng.choice(_AFFIXES) + rng.choice(_KEYWORD_SPELLINGS) + rng.choice(_AFFIXES)
        )
        closing = rng.choice(("", "]", "'", '"', "]]", "']"))
        space = rng.choice(_SPACES)
        shape = rng.randrange(5)
        if shape == 0:
            line = word + closing + ":" + space + value()
        elif shape == 1:
            operator = rng.choice(("=", "==", "===", "====", "!=", "!==", "!"))
            line = word + closing + space + operator + space + value()
        elif shape == 2:
            line = (
                word
                + closing
                + space
                + rng.choice(("=>", "=>>", ">"))
                + space
                + value()
            )
        elif shape == 3:
            filler = rng.choice(
                ("", ".x", "(", "'", "`", ",", "a" * rng.choice((49, 50, 51)))
            )
            line = word + filler + space + value() + rng.choice((";", "", " ;"))
        else:
            operator = rng.choice(("==", "!=", "===", "====", "="))
            line = value() + space + operator + space + word
        text = list(line)
        for _ in range(rng.randint(0, 3)):
            at = rng.randrange(len(text) + 1)
            roll = rng.random()
            if roll < 0.4 or not text:
                text.insert(at, rng.choice(_EDITS))
            elif roll < 0.7:
                del text[min(at, len(text) - 1)]
            else:
                text[min(at, len(text) - 1)] = rng.choice(_EDITS)
        lines.append("".join(text))
    return lines


def test_the_stand_in_agrees_with_keyword_detector_near_its_boundary() -> None:
    lines = _near_misses(20000)
    disagreements = [
        line
        for line in lines
        if contains_keyword_secret(line) != _upstream_matches(line)
    ]
    positives = sum(_upstream_matches(line) for line in lines)
    # Both verdicts must be well represented, or the comparison proves little.
    assert 0.1 * len(lines) < positives < 0.9 * len(lines)
    assert disagreements == []


_N = 65536
_LONG_LINES = {
    "keywords": "pwd" * (_N // 3),
    "keyword-quotes": "pwd'" * (_N // 4),
    "keyword-colons": "pwd:" * (_N // 4),
    "keyword-dots": "pwd." * (_N // 4),
    "keyword-comma-backticks": "pwd,`" * (_N // 5),
    "backticks": "`a" * (_N // 2),
    "quoted-comparisons": "'a'==" * (_N // 5),
    "backtick-comparisons": "`a`==" * (_N // 5),
    "unclosed-value": 'pwd:"' + "a" * _N,
    "equals": "pwd" + "=" * _N,
    "comparison-then-keywords": "'a'==" + "pwd" * (_N // 3),
    "near-filler": "pwd" + ".x" * (_N // 2),
    "words": "secret word " * (_N // 12),
    "quotes": "'\"`" * (_N // 3),
    "semicolon-backticks": "pwd`a,`;" * (_N // 8),
    "upper-case-comparisons": "'a'==PWD" * (_N // 8),
}


@pytest.mark.parametrize("line", list(_LONG_LINES.values()), ids=list(_LONG_LINES))
def test_the_stand_in_stays_fast_on_every_long_line(line: str) -> None:
    # The upstream patterns take seconds to minutes on most of these.
    start = time.perf_counter()
    contains_keyword_secret(line)
    assert time.perf_counter() - start < 0.25
