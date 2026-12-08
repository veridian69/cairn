"""Lint: SQL outside the SQLite adapter modules avoids known SQLite-only constructs.

Code above the catalogue seam must run on PostgreSQL as well as SQLite. This
scan reads every module under ``src/cairn`` with ``ast``, collects string
expressions that begin with an SQL keyword (any case) or are the first argument
of an ``execute``, ``executemany``, ``query`` or ``fetch`` call, splits each into
tokens with a small character-level tokeniser (comments, string literals and
quoted identifiers are told apart), and reports every denylisted construct in
one go. Nothing inside a string or a comment is ever flagged.

It is a lint, not a portability gate: a denylist of known SQLite-only constructs
over statically visible SQL. It cannot see SQL assembled from fragments that
neither start with a keyword nor are passed directly to an execute-like call,
nor any construct not on the list, and a clean result proves nothing.

Keywords, function names and type names are recognised only as bare words.
SQLite also accepts a quoted function name (``"glob"(a, b)``) or a quoted or
string type name (``CAST(x AS "BLOB")``); the lint does not chase those
spellings, because reading quoted words as syntax makes ordinary quoted
columns (``"LIMIT"``, ``"LIKE"``) false alarms, and Cairn's SQL quotes neither.
The identifier constructs ``rowid`` and ``sqlite_*`` are the exception: they
match quoted, since ``"rowid"`` names the same column.

The portability gate is a later slice's test that runs every catalogue
statement on PostgreSQL (Operator's ruling, 26 November 2026).
"""

import ast
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "cairn"

# Modules that may speak SQLite directly (paths relative to src/cairn). Client
# code carries no catalogue SQL at all.
SQLITE_MODULES = frozenset(
    {
        "catalogue/sqlite.py",
        "catalogue/sqlite_store.py",
        "catalogue/sqlite_verifier.py",
        "catalogue/migration.py",
        # The ownership lease's own statements (pg_lease.OWN_STATEMENTS).
        "catalogue/pg_lease.py",
        # The PostgreSQL store's own transaction control (OWN_STATEMENTS).
        "catalogue/postgres_store.py",
        # The PostgreSQL verifier's engine connection (ENGINE_STATEMENTS).
        "catalogue/postgres_verifier.py",
        # The store's pre-publication preflight (STARTUP_STATEMENTS).
        "catalogue/pg_startup.py",
        "evidence/attic.py",
        # The frozen move reader checks the SQLite scratch copy's schema.
        "legacy_sqlite/schema13.py",
        # Source custody joins the two SQLite scratch copies.
        "legacy_sqlite/custody.py",
        "operations/backup.py",
        # The backup role's PostgreSQL snapshot transaction.
        "operations/pg_backup.py",
        # Read-only PostgreSQL transactions for target preflight and outcome checks.
        "operations/pg_restore.py",
        "operations/restore.py",
    }
)
SQLITE_PREFIXES = ("client/",)

# Transaction control that a scanned module may keep, by exact text and exact
# number of occurrences. The move's owner writer (operations/move.py,
# _write_move_transaction) is PostgreSQL-only: it opens its own private owner
# connection, pins the transaction and records its transaction id before it
# sends COMMIT, so it cannot go through the store's transaction seam; its
# caller settles an uncertain commit by that id. The second COMMIT and the one
# ROLLBACK are command tags the writer compares the reply with, not statements
# it sends: they read as the same words. Every other statement in the module
# stays scanned, and any change in a count reports every occurrence again.
OWN_TRANSACTION_CONTROL = {
    ("operations/move.py", "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"): 1,
    ("operations/move.py", "COMMIT"): 2,
    ("operations/move.py", "ROLLBACK"): 1,
}
_TRANSACTION_CONTROL_LABEL = "transaction control statement"

PLACEHOLDER = "{…}"

# Calls whose first positional argument is SQL, whatever its case.
_EXECUTE_CALLS = frozenset({"execute", "executemany", "query", "fetch"})

# Statement-start keywords that make a plain string SQL. END is a transaction
# keyword but not a start keyword: as a prose word it would pull in plain strings.
_SQL_START = frozenset(
    {
        "SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "PRAGMA", "BEGIN", "COMMIT",
        "ROLLBACK", "CREATE", "DROP", "ALTER", "VACUUM", "ATTACH", "REPLACE",
        "REINDEX", "ANALYZE", "SAVEPOINT", "RELEASE",
    }
)  # fmt: skip
_TRANSACTION_CONTROL = frozenset(
    {"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE"}
)

# Cypher: the graph projection holds Cypher queries (``MATCH``, ``WITH collect(``,
# ``UNWIND``). A statement is Cypher only if it has a bare upper-case word MATCH,
# RETURN or UNWIND (``RETURNING`` is a different word) and no word SELECT.
_CYPHER_WORDS = frozenset({"MATCH", "RETURN", "UNWIND"})

# Denylist. Keywords and function names match bare words only: a quoted
# "LIKE" is a column, and a string is never syntax. The two identifier
# constructs, rowid and sqlite_* objects, match bare or quoted, because
# "rowid" names the same column as rowid.
_WORDS = {
    "GLOB": "GLOB", "LIKE": "LIKE", "PRAGMA": "PRAGMA",
    "AUTOINCREMENT": "AUTOINCREMENT", "ATTACH": "ATTACH", "VACUUM": "VACUUM",
    "REINDEX": "REINDEX", "ANALYZE": "ANALYZE",
}  # fmt: skip
_IDENTIFIERS = {"ROWID": "rowid"}
# Functions: a word followed by ``(`` (comments between are ignored).
_FUNCTIONS = {
    **{name: f"{name.lower()}(" for name in (
        "SUBSTR", "ZEROBLOB", "IFNULL", "TYPEOF", "GROUP_CONCAT", "TOTAL", "HEX",
        "UNHEX", "RANDOMBLOB", "RANDOM", "LAST_INSERT_ROWID", "CHANGES", "INSTR",
        "CHAR", "UNICODE", "LIKELIHOOD", "LIKELY", "UNLIKELY", "SQLITE_VERSION",
        "IIF",
    )},
    **{name: "date/time function" for name in (
        "DATE", "TIME", "DATETIME", "JULIANDAY", "STRFTIME", "UNIXEPOCH",
    )},
}  # fmt: skip
# Multi-word constructs: consecutive non-comment tokens (``-`` is punctuation).
_SEQUENCES = (
    ("INSERT OR", ("INSERT", "OR")),
    ("REPLACE INTO", ("REPLACE", "INTO")),
    ("INDEXED BY", ("INDEXED", "BY")),
    ("NOT INDEXED", ("NOT", "INDEXED")),
    ("WITHOUT ROWID", ("WITHOUT", "ROWID")),
    ("negative LIMIT", ("LIMIT", "-")),
)


@dataclass(frozen=True)
class Token:
    """``word``: value is the unquoted name; ``string``: its content."""

    kind: Literal["word", "string", "comment", "other"]
    value: str
    quoted: bool = False


def _quoted(text: str, start: int, close: str) -> tuple[int, str]:
    """End index and content of a quoted run; a doubled ``close`` is an escape."""
    content = ""
    i = start + 1
    while True:
        k = text.find(close, i)
        if k == -1:
            return len(text), content + text[i:]  # unterminated: to the end
        if close != "]" and text.startswith(close, k + 1):
            content += text[i : k + 1]
            i = k + 2
            continue
        return k + 1, content + text[i:k]


def tokenise(text: str) -> list[Token]:
    """Split SQL into words, strings, comments and other characters.

    Whitespace is dropped. States: normal, ``'...'`` string, ``"..."``, backtick
    and ``[...]`` quoted identifiers, ``--`` line comment, ``/* */`` block
    comment (unterminated runs to the end).
    """
    tokens: list[Token] = []
    i = 0
    while i < len(text):
        c = text[i]
        if c.isspace():
            i += 1
        elif text.startswith("--", i):
            end = text.find("\n", i)
            end = len(text) if end == -1 else end
            tokens.append(Token("comment", text[i:end]))
            i = end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = len(text) if end == -1 else end + 2
            tokens.append(Token("comment", text[i:end]))
            i = end
        elif c == "'":
            i, content = _quoted(text, i, "'")
            tokens.append(Token("string", content))
        elif c in '"`[':
            i, content = _quoted(text, i, "]" if c == "[" else c)
            tokens.append(Token("word", content, quoted=True))
        elif c.isalpha() or c == "_":
            j = i + 1
            while j < len(text) and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            tokens.append(Token("word", text[i:j]))
            i = j
        else:
            tokens.append(Token("other", c))
            i += 1
    return tokens


def _significant(text: str) -> list[Token]:
    return [t for t in tokenise(text) if t.kind != "comment"]


def _upper(token: Token) -> str | None:
    return token.value.upper() if token.kind == "word" else None


def _keyword(token: Token) -> str | None:
    """The upper-case value of a bare word, the only token that is syntax."""
    return token.value.upper() if token.kind == "word" and not token.quoted else None


def _syntax(token: Token) -> str | None:
    """A bare word or punctuation, upper case; None for strings and quoted
    identifiers, which are never keywords."""
    if token.kind == "other":
        return token.value
    return _keyword(token)


def leading_word(text: str) -> str | None:
    """The first non-comment token, upper case, if it is a bare word."""
    tokens = _significant(text)
    if tokens and tokens[0].kind == "word" and not tokens[0].quoted:
        return tokens[0].value.upper()
    return None


def sql_start_keyword(text: str) -> str | None:
    """The leading SQL keyword of ``text`` (upper case), or None if not SQL."""
    word = leading_word(text)
    if word not in _SQL_START:
        return None
    # A keyword starts a statement only when whitespace or the end follows
    # it: ``create-principal`` is an operation name, not SQL.
    tokens = _significant(text)
    first = next(i for i, t in enumerate(tokens) if t.kind == "word")
    following = tokens[first + 1] if first + 1 < len(tokens) else None
    if following is not None and following.kind == "other" and following.value == "-":
        return None
    return word


def is_cypher(text: str) -> bool:
    tokens = _significant(text)
    return any(
        t.kind == "word" and not t.quoted and t.value in _CYPHER_WORDS for t in tokens
    ) and not any(_upper(t) == "SELECT" for t in tokens)


def violations(text: str) -> list[str]:
    """Names of the denylisted constructs in one SQL statement.

    Keywords, functions and multi-word constructs are matched on bare words
    and punctuation only, so nothing in a string, a comment or a quoted
    identifier is read as syntax. The identifier constructs (``rowid``,
    ``sqlite_*``) match quoted identifiers too.
    """
    tokens = _significant(text)
    names = [_upper(t) for t in tokens]
    keywords = [_keyword(t) for t in tokens]
    found: list[str] = []

    def add(label: str) -> None:
        if label not in found:
            found.append(label)

    for i, name in enumerate(names):
        if name is None:
            continue
        keyword = keywords[i]
        if keyword in _WORDS:
            add(_WORDS[keyword])
        if name in _IDENTIFIERS:
            add(_IDENTIFIERS[name])
        if name.startswith("SQLITE_"):
            add("sqlite_ object")
        followed_by_paren = i + 1 < len(tokens) and (
            tokens[i + 1].kind == "other" and tokens[i + 1].value == "("
        )
        if followed_by_paren and keyword is not None:
            if keyword in _FUNCTIONS:
                add(_FUNCTIONS[keyword])
            if keyword.startswith("JSON_") and len(keyword) > 5:
                add("json_ function")
            if keyword == "CAST":
                tail = [_syntax(t) for t in tokens[i + 2 :]]
                for k in range(len(tail) - 2):
                    if tail[k : k + 3] == ["AS", "BLOB", ")"]:
                        add("CAST AS BLOB")
                        break
        for label, words in _SEQUENCES:
            window = tokens[i : i + len(words)]
            if len(window) == len(words) and all(
                _syntax(t) == w for t, w in zip(window, words, strict=True)
            ):
                add(label)
    if leading_word(text) in _TRANSACTION_CONTROL:
        add(_TRANSACTION_CONTROL_LABEL)
    return found


@dataclass(frozen=True)
class Statement:
    path: str
    line: int
    text: str


def _render(node: ast.expr) -> str | None:
    """Text of a string expression, with a placeholder per dynamic part."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
            else PLACEHOLDER
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _render(node.left)
        right = _render(node.right)
        if left is None and right is None:
            return None
        return (PLACEHOLDER if left is None else left) + (
            PLACEHOLDER if right is None else right
        )
    return None


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def collect_statements(tree: ast.AST, path: str) -> list[Statement]:
    """SQL-looking string expressions, each statement counted once.

    A string is collected when it begins with an SQL keyword, or when it is the
    first positional argument of an execute-like call.
    """
    found: list[Statement] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # a docstring or other bare string, never executed
        if (
            isinstance(node, ast.Call)
            and node.args
            and _call_name(node.func) in _EXECUTE_CALLS
        ):
            text = _render(node.args[0])
            if text is not None and text.strip():
                found.append(Statement(path, node.args[0].lineno, text))
                rest = [node.func, *node.args[1:], *(k.value for k in node.keywords)]
                for part in rest:
                    visit(part)
                return
        if isinstance(node, ast.expr):
            text = _render(node)
            if text is not None and sql_start_keyword(text) is not None:
                found.append(Statement(path, node.lineno, text))
                return  # parts of a collected statement are not statements
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def scan_tree(tree: ast.AST, path: str) -> tuple[list[Statement], list[Statement]]:
    """Collect, then set Cypher aside: the SQL and the Cypher statements."""
    sql: list[Statement] = []
    cypher: list[Statement] = []
    for statement in collect_statements(tree, path):
        (cypher if is_cypher(statement.text) else sql).append(statement)
    return sql, cypher


def flagged(source: str, path: str = "m.py") -> list[str]:
    """Constructs reported for a snippet, through the repository scan's pipeline."""
    sql, _ = scan_tree(ast.parse(source), path)
    return [name for statement in sql for name in violations(statement.text)]


def _scanned_modules() -> list[Path]:
    modules: list[Path] = []
    for module in sorted(SOURCE_ROOT.rglob("*.py")):
        relative = module.relative_to(SOURCE_ROOT).as_posix()
        if relative in SQLITE_MODULES or relative.startswith(SQLITE_PREFIXES):
            continue
        modules.append(module)
    return modules


def _scan() -> tuple[list[Statement], list[Statement]]:
    """The SQL statements, and the Cypher statements the scan set aside."""
    sql: list[Statement] = []
    cypher: list[Statement] = []
    for module in _scanned_modules():
        relative = module.relative_to(SOURCE_ROOT).as_posix()
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        module_sql, module_cypher = scan_tree(tree, relative)
        sql += module_sql
        cypher += module_cypher
    return sql, cypher


def _offences(sql: list[Statement]) -> list[str]:
    """Each violation, less the own transaction control at its pinned count."""
    counts = Counter((statement.path, statement.text) for statement in sql)
    return [
        f"{statement.path}:{statement.line}: {name}"
        for statement in sql
        for name in violations(statement.text)
        if not (
            name == _TRANSACTION_CONTROL_LABEL
            and OWN_TRANSACTION_CONTROL.get((statement.path, statement.text))
            == counts[(statement.path, statement.text)]
        )
    ]


def test_sql_above_the_seam_is_portable() -> None:
    sql, _ = _scan()
    offences = _offences(sql)
    assert not offences, "SQLite-only SQL outside the adapter modules:\n" + "\n".join(
        offences
    )


def test_own_transaction_control_is_pinned_by_text_and_count() -> None:
    sql, _ = _scan()
    counts = Counter((statement.path, statement.text) for statement in sql)
    assert {key: counts[key] for key in OWN_TRANSACTION_CONTROL} == (
        OWN_TRANSACTION_CONTROL
    )
    for path, text in OWN_TRANSACTION_CONTROL:
        assert violations(text) == [_TRANSACTION_CONTROL_LABEL]
        assert path not in SQLITE_MODULES

    def more(path: str, text: str) -> list[str]:
        return _offences([*sql, Statement(path, 9999, text)])

    # One more of an exempt text reports every occurrence, not only the new one.
    assert len(more("operations/move.py", "ROLLBACK")) == 2
    assert len(more("operations/move.py", "COMMIT")) == 3
    # A near miss in the same module, and the same text elsewhere, are reported.
    assert more("operations/move.py", "BEGIN") == [
        "operations/move.py:9999: transaction control statement"
    ]
    assert more("operations/pg_move.py", "COMMIT") == [
        "operations/pg_move.py:9999: transaction control statement"
    ]
    # One fewer is reported too: the remaining occurrence loses its exemption.
    commit = ("operations/move.py", "COMMIT")
    first = next(s for s in sql if (s.path, s.text) == commit)
    assert len(_offences([s for s in sql if s is not first])) == 1


def test_scan_is_not_vacuous() -> None:
    sql, _ = _scan()
    assert len(sql) >= 190  # 203 statements when set (Nov 2026)
    assert any(
        statement.path == "catalogue/transactions.py"
        and "FROM idempotency_records" in statement.text
        for statement in sql
    )


def test_scan_skips_the_sqlite_modules() -> None:
    scanned = {m.relative_to(SOURCE_ROOT).as_posix() for m in _scanned_modules()}
    assert not scanned & SQLITE_MODULES
    assert not any(path.startswith(SQLITE_PREFIXES) for path in scanned)


def test_cypher_is_set_aside_not_scanned() -> None:
    sql, cypher = _scan()
    assert cypher
    assert all(statement.path.startswith("projection/") for statement in cypher)
    assert not any(is_cypher(statement.text) for statement in sql)


_FORMS = {"variable": "q = {!r}\n", "execute": "connection.execute({!r})\n"}


@pytest.mark.parametrize("form", sorted(_FORMS))
@pytest.mark.parametrize(
    ("statement", "construct"),
    [
        ("INSERT OR IGNORE INTO t (a) VALUES (?)", "INSERT OR"),
        ("REPLACE INTO t (a) VALUES (?)", "REPLACE INTO"),
        ("SELECT a FROM t WHERE a GLOB 'x*'", "GLOB"),
        ("SELECT a FROM t WHERE a LIKE 'x%'", "LIKE"),
        ("SELECT json_extract(body, '$.a') FROM t", "json_ function"),
        ("SELECT json_extract (a, '$.b') FROM t", "json_ function"),
        ("PRAGMA foreign_keys = ON", "PRAGMA"),
        ("SELECT name FROM sqlite_schema", "sqlite_ object"),
        ("SELECT rowid FROM t", "rowid"),
        ("SELECT rowid FROM t WHERE a = 'MATCH'", "rowid"),
        ("SELECT length(CAST(body AS BLOB)) FROM t", "CAST AS BLOB"),
        ("SELECT substr(body, 1, 4) FROM t", "substr("),
        ("SELECT zeroblob(4)", "zeroblob("),
        ("SELECT datetime('now')", "date/time function"),
        ("SELECT strftime('%Y', created_at) FROM t", "date/time function"),
        ("SELECT ifnull(a, 0) FROM t", "ifnull("),
        ("SELECT TYPEOF(a) FROM t", "typeof("),
        ("SELECT a FROM t LIMIT -1", "negative LIMIT"),
        ("SELECT group_concat(a) FROM t", "group_concat("),
        ("SELECT total(a) FROM t", "total("),
        ("SELECT hex(a) FROM t", "hex("),
        ("SELECT unhex(a) FROM t", "unhex("),
        ("SELECT randomblob(8)", "randomblob("),
        ("SELECT random()", "random("),
        ("SELECT last_insert_rowid()", "last_insert_rowid("),
        ("SELECT changes()", "changes("),
        ("SELECT instr(a, 'x') FROM t", "instr("),
        ("SELECT char(65)", "char("),
        ("SELECT unicode(a) FROM t", "unicode("),
        ("SELECT likelihood(a, 0.5) FROM t", "likelihood("),
        ("SELECT likely(a) FROM t", "likely("),
        ("SELECT unlikely(a) FROM t", "unlikely("),
        ("SELECT sqlite_version()", "sqlite_version("),
        ("SELECT iif(a, 1, 2) FROM t", "iif("),
        ("ATTACH DATABASE 'x' AS x", "ATTACH"),
        ("VACUUM", "VACUUM"),
        ("REINDEX t", "REINDEX"),
        ("ANALYZE t", "ANALYZE"),
        ("SELECT a FROM t INDEXED BY i", "INDEXED BY"),
        ("SELECT a FROM t NOT INDEXED", "NOT INDEXED"),
        ("CREATE TABLE t (a INTEGER) WITHOUT ROWID", "WITHOUT ROWID"),
        ("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT)", "AUTOINCREMENT"),
        ("BEGIN IMMEDIATE", "transaction control statement"),
        ("COMMIT", "transaction control statement"),
        ("ROLLBACK", "transaction control statement"),
    ],
)
def test_detector_flags_sqlite_only_constructs(
    form: str, statement: str, construct: str
) -> None:
    assert construct in flagged(_FORMS[form].format(statement))


@pytest.mark.parametrize(
    ("statement", "path", "construct"),
    [
        ("REPLACE INTO t VALUES (?)", "m.py", "REPLACE INTO"),
        ("select a from t where a glob ?", "m.py", "GLOB"),
        ("select a from t where a like ?", "m.py", "LIKE"),
        ("SELECT json_extract (a, '$.b') FROM t", "m.py", "json_ function"),
        ("SELECT TYPEOF(a) FROM t", "m.py", "typeof("),
        ("select a from t limit -1", "m.py", "negative LIMIT"),
        ("SELECT rowid FROM t WHERE a = 'MATCH'", "projection/x.py", "rowid"),
    ],
)
def test_executed_sql_is_flagged_whatever_its_case(
    statement: str, path: str, construct: str
) -> None:
    source = f"conn.execute({statement!r}, (1,))\n"
    assert construct in flagged(source, path)


@pytest.mark.parametrize(
    ("source", "path", "construct"),
    [
        ('q = "select rowid from t"\n', "m.py", "rowid"),
        ('q = "begin immediate"\n', "m.py", "transaction control statement"),
        ('c.execute("begin immediate")\n', "m.py", "transaction control statement"),
        ('c.execute("/* note */ COMMIT")\n', "m.py", "transaction control statement"),
        ('c.execute("-- note\\nCOMMIT")\n', "m.py", "transaction control statement"),
        ('c.execute("end")\n', "m.py", "transaction control statement"),
        ('c.execute("savepoint s")\n', "m.py", "transaction control statement"),
        ('c.execute("release s")\n', "m.py", "transaction control statement"),
        (
            "q = \"WITH x AS (SELECT rowid FROM t WHERE a = 'MATCH') SELECT * FROM x\"\n",
            "projection/x.py",
            "rowid",
        ),
    ],
)
def test_start_keywords_and_comments_are_case_insensitive(
    source: str, path: str, construct: str
) -> None:
    assert construct in flagged(source, path)


def test_words_inside_literals_are_not_flagged() -> None:
    assert flagged("c.execute(\"SELECT a FROM t WHERE b = 'GLOB'\")\n") == []
    assert flagged("c.execute(\"SELECT a FROM t WHERE b = 'it''s LIKE'\")\n") == []


@pytest.mark.parametrize(
    ("source", "path", "expected"),
    [
        ("c.execute('SELECT \"rowid\" FROM t')\n", "m.py", ["rowid"]),
        ('c.execute("UPDATE t /* MATCH */ SET x = rowid")\n', "m.py", ["rowid"]),
        ('c.execute("SELECT [rowid] FROM t")\n', "m.py", ["rowid"]),
        ('c.execute("SELECT `rowid` FROM t")\n', "m.py", ["rowid"]),
        ('c.execute("SELECT a FROM t -- rowid")\n', "m.py", []),
        ('c.execute("SELECT a /* GLOB */ FROM t")\n', "m.py", []),
        (
            "c.execute(\"SELECT '--' FROM t WHERE c = rowid\")\n",
            "m.py",
            ["rowid"],
        ),
        (
            "c.execute(\"SELECT 'a /* b' FROM t WHERE c GLOB ?\")\n",
            "m.py",
            ["GLOB"],
        ),
        ("c.execute(\"SELECT a FROM t WHERE b = 'rowid'\")\n", "m.py", []),
        (
            'c.execute("SELECT json_extract /* x */ (a, 1) FROM t")\n',
            "m.py",
            ["json_ function"],
        ),
        (
            'c.execute("select a from t limit /* x */ -1")\n',
            "m.py",
            ["negative LIMIT"],
        ),
        (
            'c.execute("INSERT /* x */ OR IGNORE INTO t VALUES (1)")\n',
            "m.py",
            ["INSERT OR"],
        ),
    ],
)
def test_tokens_separate_comments_strings_and_identifiers(
    source: str, path: str, expected: list[str]
) -> None:
    assert flagged(source, path) == expected


def test_cypher_is_set_aside_by_tokens() -> None:
    source = (
        'g.query("MATCH (n) RETURN n")\n'
        'c.execute("UPDATE t /* MATCH */ SET x = rowid")\n'
    )
    sql, cypher = scan_tree(ast.parse(source), "projection/x.py")
    assert [s.text for s in cypher] == ["MATCH (n) RETURN n"]
    assert [s.text for s in sql] == ["UPDATE t /* MATCH */ SET x = rowid"]


def _shape(text: str) -> list[tuple[str, str, bool]]:
    return [(t.kind, t.value, t.quoted) for t in tokenise(text)]


def test_tokeniser_handles_escapes_and_comments() -> None:
    assert _shape("a 'it''s' b") == [
        ("word", "a", False),
        ("string", "it's", False),
        ("word", "b", False),
    ]
    assert _shape('"a""b"') == [("word", 'a"b', True)]
    assert _shape("'--' x") == [("string", "--", False), ("word", "x", False)]
    assert _shape("'/*' x") == [("string", "/*", False), ("word", "x", False)]
    assert _shape("a -- b\nc") == [
        ("word", "a", False),
        ("comment", "-- b", False),
        ("word", "c", False),
    ]
    assert _shape("a /* b") == [("word", "a", False), ("comment", "/* b", False)]
    assert _shape("[a b] `c`") == [("word", "a b", True), ("word", "c", True)]
    assert _shape("'open") == [("string", "open", False)]


@pytest.mark.parametrize("call", ["execute", "executemany", "query", "fetch"])
def test_first_argument_of_execute_like_calls_is_collected(call: str) -> None:
    tree = ast.parse(f'x.{call}("update t set a = ?", (1,))\n{call}("vacuum")\n')
    assert [s.text for s in collect_statements(tree, "m.py")] == [
        "update t set a = ?",
        "vacuum",
    ]


def test_execute_rule_ignores_other_arguments_and_calls() -> None:
    source = 'x.execute(q, "hello")\nx.run("world")\nx.execute(1)\n'
    assert collect_statements(ast.parse(source), "m.py") == []


def test_string_collected_by_both_rules_counts_once() -> None:
    tree = ast.parse('conn.execute("SELECT a FROM t")\nconn.execute(f"SELECT {x}")\n')
    assert len(collect_statements(tree, "m.py")) == 2


def test_cypher_set_aside_is_narrow() -> None:
    source = (
        'g.query("MATCH (n) RETURN n")\n'
        'g.query("WITH 1 AS x UNWIND [x] AS y RETURN y")\n'
        "c.execute(\"SELECT a FROM t WHERE a = 'MATCH'\")\n"
    )
    sql, cypher = scan_tree(ast.parse(source), "projection/x.py")
    assert [s.text for s in cypher] == [
        "MATCH (n) RETURN n",
        "WITH 1 AS x UNWIND [x] AS y RETURN y",
    ]
    assert [s.text for s in sql] == ["SELECT a FROM t WHERE a = 'MATCH'"]


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT payload_length, updated_at FROM t WHERE length(body) > 0",
        "INSERT INTO t (a) VALUES (?) ON CONFLICT (a) DO NOTHING RETURNING a",
        "SELECT coalesce(sum(n), 0), count(*) FROM t ORDER BY a NULLS LAST LIMIT 5",
        "SELECT a FROM t UNION SELECT a FROM u",
        f"SELECT a FROM t WHERE b = {PLACEHOLDER}",
    ],
)
def test_detector_passes_portable_statements(statement: str) -> None:
    assert flagged(f"conn.execute({statement!r})\n") == []


def test_collector_handles_concatenation_and_skips_docstrings() -> None:
    source = (
        '"""SELECT docstring FROM nowhere"""\n'
        "def f(x: str) -> None:\n"
        '    """INSERT OR IGNORE in a docstring is not SQL."""\n'
        '    a = "SELECT a " "FROM t"\n'
        '    b = f"SELECT {x} " + "FROM u WHERE a GLOB 1"\n'
        '    c = "not sql"\n'
    )
    found = collect_statements(ast.parse(source), "m.py")
    assert [(s.line, s.text) for s in found] == [
        (4, "SELECT a FROM t"),
        (5, f"SELECT {PLACEHOLDER} FROM u WHERE a GLOB 1"),
    ]


def test_an_operation_name_is_not_a_statement() -> None:
    assert sql_start_keyword("create-principal") is None
    assert sql_start_keyword("replace") == "REPLACE"
    assert sql_start_keyword("CREATE TABLE t (a)") == "CREATE"


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM (SELECT CAST('a' AS TEXT), 'AS' BLOB) AS q",
        'SELECT "LIMIT" - 1 FROM (SELECT 4 AS "LIMIT") AS t',
        'SELECT "LIKE" FROM t',
        "SELECT a FROM t WHERE b = 'INSERT' OR c = ?",
        'SELECT "date"(x) FROM t',
    ],
)
def test_strings_and_quoted_identifiers_are_not_syntax(statement: str) -> None:
    assert flagged(f"connection.execute({statement!r})\n") == []


def test_a_quoted_rowid_is_still_rowid() -> None:
    assert "rowid" in violations('SELECT "rowid" FROM t')
