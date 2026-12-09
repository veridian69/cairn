"""``cairn_app``'s table privileges, derived from the code above the seam.

The privilege manifest's ``cairn_app`` table entries are this module's
output (plan slice 3, Task B3). It regenerates, at the checkout's head, what
the seam inventory's section 3 lists: every SQL string expression in
``src/cairn``, read from the syntax tree, outside the modules that import
``sqlite3`` and outside the engine adapters, which hold each engine's own
SQL and do not run as ``cairn_app``. For each Cairn table it records the
verbs the statements use and, for UPDATE, the columns they set, including
those of ``ON CONFLICT ... DO UPDATE SET``; and the tables each statement
reads.

A statement whose table is not a literal is resolved by hand in
``DYNAMIC_TABLES``, keyed by module and statement text, with the fixed set
the code chooses from. A dynamic table that is not listed there raises, so a
new one cannot be dropped silently; nor can an entry that no longer matches
a statement.

Run as a script to print the derived table::

    uv run --locked python tests/support/pg_app_privileges.py
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src" / "cairn"
SCHEMA = "cairn"

# The engine adapters: SQLite's own modules, and PostgreSQL's, which run as
# cairn_owner (the runner, the digest and the privilege manifest), the
# PostgreSQL store, whose own statements are not registered shapes, and the
# backup, which runs as cairn_backup, the restore's target checks and the
# move's load, which runs as cairn_owner. Modules that import sqlite3 are
# left out as well, by the import itself.
ADAPTER_MODULES = frozenset(
    {
        "catalogue/migration.py",
        "catalogue/sqlite.py",
        "catalogue/sqlite_store.py",
        "catalogue/sqlite_verifier.py",
        "catalogue/pg_definition.py",
        "catalogue/pg_lease.py",
        "catalogue/pg_migration.py",
        "catalogue/pg_privileges.py",
        # The application login probe only reads session_user. The
        # superuser and migration owner run the SQL that accesses relations.
        "catalogue/pg_provisioning.py",
        "catalogue/pg_startup.py",
        "catalogue/postgres_store.py",
        "catalogue/postgres_verifier.py",
        "operations/move.py",
        "operations/move_load.py",
        "operations/pg_backup.py",
        "operations/pg_restore.py",
    }
)

# Statements whose table is chosen at run time, from a fixed set, and that
# set. Each entry was read from the code that builds the statement.
DYNAMIC_TABLES: dict[tuple[str, str], tuple[str, ...]] = {
    # _visible_reference: table is Literal["facts", "evidence_records"].
    (
        "authority/proposals.py",
        "SELECT realm_id, scope_segments, classification FROM {table} WHERE {column}=?",
    ): ("facts", "evidence_records"),
    # The loop over the two tables just above the statement.
    (
        "authority/sessions.py",
        "SELECT 1 FROM {table} WHERE session_id = ? AND turn_id = ?",
    ): ("memory_session_preparations", "memory_session_abandonments"),
    # _read, called with each cache table; only the extraction cache is
    # read with a fact_id.
    (
        "catalogue/extraction_cache.py",
        "SELECT payload FROM {table} WHERE cache_key = ?{order}",
    ): ("projection_extraction_cache", "projection_embedding_cache"),
    (
        "catalogue/extraction_cache.py",
        "SELECT payload FROM {table} WHERE cache_key = ? AND fact_id = ?",
    ): ("projection_extraction_cache",),
    # _rows, called with these five tables.
    ("catalogue/proposal_verification.py", "SELECT {columns} FROM {table}"): (
        "idempotency_records",
        "memory_proposals",
        "memory_proposal_decisions",
        "facts",
        "evidence_records",
    ),
    # The loop over the two outboxes just above the statement.
    (
        "catalogue/proposal_verification.py",
        "SELECT 1 FROM {table} WHERE mutation_id=?",
    ): ("projection_outbox", "evidence_outbox"),
    # _rows, called with the two tables named and every _TABLE_ACTIONS key.
    ("catalogue/session_verification.py", "SELECT * FROM {table}"): (
        "idempotency_records",
        "memory_session_operations",
        "memory_sessions",
        "memory_session_turns",
        "memory_session_preparations",
        "memory_session_abandonments",
        "memory_session_visits",
        "memory_session_acknowledgements",
        "memory_session_commit_claims",
        "memory_session_terminals",
    ),
}

# What the five insert guards read, as the inserting role: they are SECURITY
# INVOKER (0001_baseline.sql, the guard functions).
GUARD_READS = frozenset(
    {
        "principals",
        "memory_session_preparations",
        "memory_session_abandonments",
        "memory_session_commit_claims",
    }
)

_LEADING = re.compile(r"\s*(SELECT|INSERT|UPDATE|DELETE|WITH|REPLACE)\b", re.IGNORECASE)
_NAME = r"(\{[^}]*\}|[A-Za-z_][A-Za-z0-9_.]*)"
_INSERT = re.compile(rf"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+{_NAME}", re.IGNORECASE)
_UPDATE = re.compile(
    rf"UPDATE\s+(?:OR\s+\w+\s+)?{_NAME}\s+SET\s+(.*?)(?:\s+WHERE\b|\s+RETURNING\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_DELETE = re.compile(rf"DELETE\s+FROM\s+{_NAME}", re.IGNORECASE)
_UPSERT = re.compile(
    r"ON\s+CONFLICT\b.*?\bDO\s+UPDATE\s+SET\s+(.*?)(?:\s+WHERE\b|\s+RETURNING\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_READ = re.compile(rf"\b(?:FROM|JOIN)\s+{_NAME}", re.IGNORECASE)
_TABLE_NAME = re.compile(r"CREATE TABLE (cairn(?:_index)?)\.([a-z_]+)")


def baseline_tables() -> dict[str, str]:
    """Every table the baseline creates, unqualified, with its schema. A
    name is unique across the two schemas, since statements name tables
    unqualified under the store's search path."""
    baseline = SOURCE / "catalogue" / "pg" / "0001_baseline.sql"
    found = _TABLE_NAME.findall(baseline.read_text(encoding="utf-8"))
    tables = {name: schema for schema, name in found}
    assert len(tables) == len(found), found
    return tables


def cairn_tables() -> frozenset[str]:
    """The tables the baseline creates in the ``cairn`` schema, unqualified."""
    return frozenset(n for n, schema in baseline_tables().items() if schema == SCHEMA)


@dataclass(frozen=True, slots=True)
class Statement:
    module: str
    line: int
    text: str


@dataclass
class TableUse:
    verbs: set[str] = field(default_factory=set)
    update_columns: set[str] = field(default_factory=set)
    read: bool = False
    sites: set[str] = field(default_factory=set)


def _imports_sqlite(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] == "sqlite3" for alias in node.names
        ):
            return True
        if (
            isinstance(node, ast.ImportFrom)
            and (node.module or "").split(".")[0] == "sqlite3"
        ):
            return True
    return False


def _render(node: ast.expr) -> str | None:
    """A string expression's text, each interpolation as ``{source}``;
    None for anything that is not built from string literals."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            else:
                assert isinstance(value, ast.FormattedValue)
                parts.append("{" + ast.unparse(value.value) + "}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _render(node.left), _render(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else "{" + ast.unparse(node.left) + "}") + (
            right if right is not None else "{" + ast.unparse(node.right) + "}"
        )
    return None


def _docstrings(tree: ast.Module) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                found.add(id(body[0].value))
    return found


def modules() -> Iterator[tuple[str, ast.Module]]:
    """Each module above the seam, relative to ``src/cairn``, parsed."""
    for path in sorted(SOURCE.rglob("*.py")):
        relative = path.relative_to(SOURCE).as_posix()
        if relative in ADAPTER_MODULES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _imports_sqlite(tree):
            continue
        yield relative, tree


def statements() -> list[Statement]:
    """Every whole string expression that begins with an SQL keyword, as
    one line of text, docstrings aside."""
    found = []
    for module, tree in modules():
        docstrings = _docstrings(tree)
        inside: set[int] = set()
        for node in ast.walk(tree):
            if id(node) in inside or not isinstance(
                node, ast.Constant | ast.JoinedStr | ast.BinOp
            ):
                continue
            text = _render(node)
            if text is None:
                continue
            inside.update(id(child) for child in ast.walk(node))
            if id(node) in docstrings or not _LEADING.match(text):
                continue
            found.append(Statement(module, node.lineno, " ".join(text.split())))
    return sorted(found, key=lambda s: (s.module, s.line))


def _columns(assignments: str) -> set[str]:
    columns, depth, start = set(), 0, 0
    pieces = []
    for index, character in enumerate(assignments):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "," and depth == 0:
            pieces.append(assignments[start:index])
            start = index + 1
    pieces.append(assignments[start:])
    for piece in pieces:
        match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", piece)
        assert match is not None, assignments
        columns.add(match[1])
    return columns


@dataclass
class Derived:
    tables: dict[str, TableUse]
    # Statements with a dynamic table, as resolved.
    dynamic: dict[tuple[str, str], tuple[str, ...]]
    # SQL-shaped strings that name no Cairn table (Cypher, prose).
    ignored: list[Statement]


def derive() -> Derived:
    schemas = baseline_tables()
    known = frozenset(schemas)
    tables = {name: TableUse() for name in sorted(known)}
    dynamic: dict[tuple[str, str], tuple[str, ...]] = {}
    ignored = []

    def resolve(statement: Statement, name: str) -> tuple[str, ...]:
        if name.startswith("{"):
            key = (statement.module, statement.text)
            if key not in DYNAMIC_TABLES:
                raise AssertionError(
                    f"{statement.module}:{statement.line}: unresolved dynamic table "
                    f"{name} in {statement.text!r}"
                )
            dynamic[key] = DYNAMIC_TABLES[key]
            return DYNAMIC_TABLES[key]
        schema, _, bare = name.rpartition(".")
        return (bare,) if bare in known and schema in ("", schemas[bare]) else ()

    for statement in statements():
        text, site = statement.text, f"{statement.module}:{statement.line}"
        touched = False
        writes: list[tuple[str, str, set[str]]] = []
        if (insert := _INSERT.match(text)) is not None:
            writes.append(("INSERT", insert[1], set()))
            if (upsert := _UPSERT.search(text)) is not None:
                writes.append(("UPDATE", insert[1], _columns(upsert[1])))
        elif (update := _UPDATE.match(text)) is not None:
            writes.append(("UPDATE", update[1], _columns(update[2])))
        elif (delete := _DELETE.match(text)) is not None:
            writes.append(("DELETE", delete[1], set()))
        for verb, name, columns in writes:
            for table in resolve(statement, name):
                use = tables[table]
                use.verbs.add(verb)
                use.update_columns |= columns
                use.sites.add(site)
                touched = True
        for name in _READ.findall(text):
            for table in resolve(statement, name):
                tables[table].read = True
                touched = True
        if not touched:
            ignored.append(statement)
    stale = set(DYNAMIC_TABLES) - set(dynamic)
    if stale:
        raise AssertionError(f"DYNAMIC_TABLES entries match no statement: {stale}")
    for table in GUARD_READS:
        tables[table].read = True
    return Derived(tables, dynamic, ignored)


def derived_table_privileges(derived: Derived) -> dict[str, dict[str, object]]:
    """Per table read or written, the privileges the statements need, in
    the manifest's shape (``privileges`` and column ``UPDATE``)."""
    schemas = baseline_tables()
    out: dict[str, dict[str, object]] = {}
    for name, use in derived.tables.items():
        privileges = sorted(
            ({"SELECT"} if use.read else set())
            | {verb for verb in use.verbs if verb != "UPDATE"}
        )
        entry: dict[str, object] = {"privileges": privileges}
        if "UPDATE" in use.verbs:
            entry["columns"] = {"UPDATE": sorted(use.update_columns)}
        if privileges or "UPDATE" in use.verbs:
            out[f"{schemas[name]}.{name}"] = entry
    return out


def main() -> None:
    derived = derive()
    print(json.dumps(derived_table_privileges(derived), indent=2))
    for (module, text), resolved in sorted(derived.dynamic.items()):
        print(f"dynamic {module}: {text!r} -> {', '.join(resolved)}")
    unread = sorted(
        name for name, use in derived.tables.items() if not (use.read or use.verbs)
    )
    print(f"neither read nor written by a statement: {', '.join(unread) or 'none'}")


if __name__ == "__main__":
    main()
