"""The lexical scanner (plan slice 3, Task C1 Step 1, and the PR C
addendum, round 1 answer 2): the placeholder rewrite and the normaliser
that folds IN lists and nothing else."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cairn.catalogue.sql_scan import (
    Shape,
    SqlScanError,
    normalise,
    pieces,
    placeholder_count,
    to_numbered,
    to_pyformat,
)


def test_a_bare_placeholder_becomes_a_driver_placeholder() -> None:
    assert to_pyformat("SELECT a FROM t WHERE b = ? AND c = ?") == (
        "SELECT a FROM t WHERE b = %s AND c = %s"
    )
    assert to_numbered("SELECT a FROM t WHERE b = ? AND c = ?") == (
        "SELECT a FROM t WHERE b = $1 AND c = $2",
        2,
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT '?' FROM t",
        "SELECT 'it''s ?' FROM t",
        'SELECT "?col" FROM t',
        'SELECT "a""?" FROM t',
        "SELECT 1 -- what?\nFROM t",
        "SELECT 1 /* a /* nested ? */ still ? */ FROM t",
        "SELECT $$?$$ FROM t",
        "SELECT $tag$ ? $other$ ? $tag$ FROM t",
        "SELECT E'\\'?' FROM t",
    ],
)
def test_a_placeholder_inside_a_literal_identifier_or_comment_is_untouched(
    sql: str,
) -> None:
    assert placeholder_count(sql) == 0
    assert to_numbered(sql) == (sql, 0)
    assert to_pyformat(sql) == sql


def test_every_percent_is_doubled_and_only_bare_placeholders_change() -> None:
    assert to_pyformat("SELECT '5%?', a % ? FROM t -- 1%") == (
        "SELECT '5%%?', a %% %s FROM t -- 1%%"
    )


@pytest.mark.parametrize(
    "sql",
    ["SELECT 'open", 'SELECT "open', "SELECT /* /* */", "SELECT $x$ open"],
)
def test_an_unterminated_piece_is_refused(sql: str) -> None:
    with pytest.raises(SqlScanError):
        pieces(sql)


def test_a_dollar_inside_an_identifier_does_not_open_a_quote() -> None:
    assert placeholder_count("SELECT a$b$ FROM t WHERE c = ?") == 1


_CODE = st.text(alphabet="abc =,()IN\n?", max_size=12).filter(
    lambda s: "--" not in s and "/*" not in s
)
_LITERAL = st.text(alphabet="ab?%'\n", max_size=8).map(
    lambda s: "'" + s.replace("'", "''") + "'"
)
_QUOTED = st.text(alphabet='ab?"', min_size=1, max_size=8).map(
    lambda s: '"' + s.replace('"', '""') + '"'
)
_LINE = st.text(alphabet="ab? '", max_size=8).map(lambda s: "--" + s + "\n")
_BLOCK = st.text(alphabet="ab? '", max_size=8).map(lambda s: "/*" + s + "*/")
_DOLLAR = st.text(alphabet="ab? '", max_size=8).map(lambda s: "$q$" + s + "$q$")


@settings(max_examples=300, deadline=None)
@given(
    st.lists(
        st.one_of(
            _CODE.map(lambda s: ("code", s)),
            _LITERAL.map(lambda s: ("other", s)),
            _QUOTED.map(lambda s: ("other", s)),
            _LINE.map(lambda s: ("other", s)),
            _BLOCK.map(lambda s: ("other", s)),
            _DOLLAR.map(lambda s: ("other", s)),
        ),
        max_size=10,
    )
)
def test_the_placeholder_count_equals_the_bare_question_marks(
    parts: list[tuple[str, str]],
) -> None:
    # Code next to a dollar quote must not end in an identifier character,
    # or the $ would belong to the identifier; a comma keeps them apart, and
    # keeps two literals from reading as one continued across a line.
    sql = " , ".join(text for _, text in parts)
    bare = sum(text.count("?") for kind, text in parts if kind == "code")
    assert "".join(p.text for p in pieces(sql)) == sql
    assert placeholder_count(sql) == bare
    assert to_numbered(sql)[1] == bare
    assert to_pyformat(sql).replace("%%", "").count("%s") == bare
    shape, lengths = normalise(sql)
    # Folding keeps every placeholder: the segments hold the rest.
    assert sum(lengths) + sum(placeholder_count(s) for s in shape.segments) == bare
    assert normalise(shape.render(lengths))[0] == shape


def test_only_an_in_list_folds() -> None:
    shape, lengths = normalise("SELECT a FROM t WHERE b IN (?, ?,?) AND c = ?")
    assert shape == Shape(("SELECT a FROM t WHERE b IN ", " AND c = ?"))
    assert lengths == (3,)
    assert normalise("SELECT a FROM t WHERE b NOT IN(?)") == (
        Shape(("SELECT a FROM t WHERE b NOT IN", "")),
        (1,),
    )
    for unfolded in (
        "INSERT INTO t (a, b) VALUES (?, ?)",
        "SELECT a FROM t WHERE (a, b) > (?, ?)",
        "SELECT coalesce(?, ?) FROM t",
        "SELECT a FROM t WHERE b IN (?, 'x')",
        "SELECT a FROM t WHERE b IN (? /* c */, ?)",
        "SELECT a FROM t WHERE b IN (SELECT ?)",
        "SELECT a FROM t WHERE bIN (?)",
        "SELECT a FROM t WHERE b IN ()",
    ):
        shape, lengths = normalise(unfolded)
        assert shape == Shape((unfolded,)), unfolded
        assert lengths == ()


def test_a_list_inside_a_literal_is_its_own_text() -> None:
    one = normalise("SELECT 'IN (?)'")
    two = normalise("SELECT 'IN (?, ?)'")
    assert one == (Shape(("SELECT 'IN (?)'",)), ())
    assert two == (Shape(("SELECT 'IN (?, ?)'",)), ())
    assert one != two


def test_lengths_share_a_shape_and_spacing_inside_the_list_does_not_count() -> None:
    a = normalise("SELECT a FROM t WHERE b IN (?) AND c IN (?, ?)")
    b = normalise("SELECT a FROM t WHERE b IN ( ?,? , ? ) AND c IN (?)")
    assert a[0] == b[0]
    assert (a[1], b[1]) == ((1, 2), (3, 1))
    assert a[0].render((2, 2)) == "SELECT a FROM t WHERE b IN (?, ?) AND c IN (?, ?)"


def test_no_text_equals_a_marker() -> None:
    # A shape with a list and a shape without one can never be equal,
    # whatever the text of either: the list is a position, not a string.
    with_list = normalise("SELECT a FROM t WHERE b IN (?)")[0]
    for text in ("SELECT a FROM t WHERE b IN ", "SELECT a FROM t WHERE b IN (?+)"):
        assert normalise(text)[0] != with_list
    with pytest.raises(ValueError):
        with_list.render(())
    with pytest.raises(ValueError):
        with_list.render((0,))


def test_a_line_comment_ends_at_a_carriage_return() -> None:
    # The server ends a -- comment at CR as at LF (scan.l non_newline);
    # SQLite only at LF, so a lone CR is refused and only CRLF is read.
    with pytest.raises(SqlScanError):
        placeholder_count("SELECT 1 AS a -- c\r, ? AS b")
    assert placeholder_count("SELECT 1 AS a -- c?\r\n, ? AS b") == 1


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELECT 1;", id="trailing-semicolon"),
        pytest.param("SELECT 1; COMMIT", id="two-commands"),
        pytest.param("SELECT 1 -- c\r; COMMIT", id="cr-hidden-command"),
        pytest.param("SELECT 'a'\n'b'", id="continued-literal"),
        pytest.param("SELECT E'a' -- c\n'?'", id="continued-through-comment"),
        pytest.param("SELECT 'a' /* \r */ 'b'", id="continued-through-block"),
        pytest.param("SELECT U&'d\\0061t'", id="unicode-literal"),
        pytest.param('SELECT u&"x" FROM t', id="unicode-identifier"),
        pytest.param("SELECT a FROM t WHERE b IN (?\u00a0, ?)", id="nbsp-in-list"),
        pytest.param("SELECT a\u2003FROM t", id="em-space"),
        pytest.param("SELECT \u00e9 FROM t", id="non-ascii-word"),
        pytest.param("SELECT $\u00e9$x$\u00e9$", id="non-ascii-tag"),
        pytest.param("SELECT 1\u00e9", id="non-ascii-number"),
        pytest.param("SELECT 1 \u00b1 2", id="non-ascii-symbol"),
        pytest.param("SELECT 1\x0c", id="form-feed"),
        pytest.param("SELECT 1\x0b", id="vertical-tab"),
        pytest.param("SELECT '\x00'", id="nul-in-literal"),
        pytest.param("SELECT 1\x85", id="c1-control"),
        pytest.param("SELECT 1\x7f", id="delete"),
    ],
)
def test_a_form_the_server_could_read_otherwise_is_refused(sql: str) -> None:
    with pytest.raises(SqlScanError):
        normalise(sql)


def test_non_ascii_stays_admitted_inside_literals_identifiers_and_comments() -> None:
    sql = "SELECT '\u00e9?', \"\u00e9\" FROM t -- \u00a0?\n WHERE a = ? /* \u2003 */"
    assert placeholder_count(sql) == 1
    # A literal across lines in one piece is not a continuation.
    assert placeholder_count("SELECT 'a\nb', ?") == 1
    # Literals on one line with a comma between are two literals.
    assert placeholder_count("SELECT 'a',\n'b', ?") == 1


def test_a_comment_inside_an_in_list_stops_the_fold() -> None:
    for sql in (
        "SELECT a FROM t WHERE b IN (? /* c */, ?)",
        "SELECT a FROM t WHERE b IN -- c\n(?)",
        "SELECT a FROM t WHERE b IN (?, -- c\r\n?)",
    ):
        assert normalise(sql) == (Shape((sql,)), ()), sql
    # The server's other whitespace between the tokens folds.
    assert normalise("SELECT a FROM t WHERE b IN\r\n(\t?\n,\r\n?\t)")[1] == (2,)


@pytest.fixture
def server_session(postgres_server: Any) -> Iterator[psycopg.Connection[Any]]:
    """A session whose own setting is the one the scanner does not assume,
    pinned for its transaction by the resolver's own ``pin_session``."""
    from support.pg_statements import pin_session

    with psycopg.connect(postgres_server.conninfo().reveal()) as connection:
        connection.execute("SET standard_conforming_strings = off")
        connection.commit()
        pin_session(connection, "public")
        try:
            yield connection
        finally:
            connection.rollback()


_SERVER_VALUES = st.lists(
    st.characters(codec="utf-8", categories=("L", "N", "P", "S", "Zs"))
    | st.sampled_from(["'", "\\", "$", "?", "%", "\n", "\r", "\t", "--", "/*", "*/"]),
    max_size=10,
).map("".join)
_SERVER_SEPARATORS = st.sampled_from(
    [
        "",
        " -- x?'\n",
        " -- x?'\r\n",
        " /* x?' */",
        " /* /* ? */ '\r\n */",
        "\r\n",
        "\t",
    ]
)


def _server_literal(value: str, encoding: str) -> str:
    if encoding == "escape":
        return "E'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if encoding == "dollar" and (value + "$q$").find("$q$") == len(value):
        return f"$q${value}$q$"
    return "'" + value.replace("'", "''") + "'"


@pytest.mark.postgres
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    st.lists(
        st.tuples(
            _SERVER_VALUES,
            st.sampled_from(["standard", "escape", "dollar", "placeholder"]),
            _SERVER_SEPARATORS,
        ),
        min_size=1,
        max_size=6,
    )
)
def test_the_scanners_placeholders_literals_and_comments_agree_with_the_server(
    server_session: psycopg.Connection[Any], items: list[tuple[str, str, str]]
) -> None:
    """What this proves: for a SELECT list of generated literals and bare
    placeholders, each followed by a generated comment or whitespace (line
    comments ending in LF or CRLF, nested block comments, all holding
    quotes, ``?`` and ``%``), the scanner counts exactly the placeholders
    written, and the server, sent the scanner's rewrite with one value per
    placeholder, returns exactly the literals and values written, in order.
    So the two agree on where every literal, comment and placeholder is. It
    does not prove agreement for forms the generator does not write."""
    parts, values, expected = [], [], []
    for value, encoding, separator in items:
        if encoding == "placeholder":
            parts.append(f"?::text{separator}")
            values.append(value)
        else:
            parts.append(f"{_server_literal(value, encoding)}{separator}")
        expected.append(value)
    text = "SELECT " + ", ".join(parts)
    assert placeholder_count(text) == len(values)
    row = server_session.execute(to_pyformat(text), values).fetchone()
    assert row == tuple(expected)


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELECT 1 -- comment\r, ?", id="line-comment"),
        pytest.param("SELECT 1 /* a\r */, ?", id="block-comment"),
        pytest.param("SELECT 1\r, ?", id="code"),
        pytest.param("SELECT 1 -- c\r\r\n, ?", id="cr-before-crlf"),
        pytest.param("SELECT 1, ?\r", id="at-the-end"),
    ],
)
def test_a_bare_carriage_return_outside_a_literal_is_refused(sql: str) -> None:
    """PostgreSQL ends a line comment at a lone CR and SQLite does not."""
    with pytest.raises(SqlScanError, match="carriage return"):
        normalise(sql)


def test_crlf_reads_as_lf_and_a_cr_inside_a_literal_is_admitted() -> None:
    lf, crlf = "SELECT 1 -- comment\n, ?", "SELECT 1 -- comment\r\n, ?"
    assert placeholder_count(crlf) == placeholder_count(lf) == 1
    assert [p.kind for p in pieces(crlf)] == [p.kind for p in pieces(lf)]
    assert normalise(crlf)[1] == normalise(lf)[1] == ()
    for sql in ("SELECT 'a\rb', ?", 'SELECT "a\rb", ?', "SELECT $q$a\rb$q$, ?"):
        assert placeholder_count(sql) == 1, sql
