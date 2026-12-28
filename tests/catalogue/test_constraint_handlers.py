"""Handlers that read on after a failure use a savepoint (plan slice 3,
PR C, Task C4 Step 3), held as a reviewed inventory.

The checker finds, from the syntax, every ``except`` handler in
``src/cairn`` that catches ``StoreError`` or a subclass of it
(``StoreConstraintViolation`` among them), alone or in a tuple, by its
name, through a module, or under an alias bound by ``from ... import ... as
...``. The hierarchy starts at the classes ``src/cairn/catalogue/store.py``
derives from ``StoreError`` and takes in every class in ``src`` deriving
from one, a base named directly, through a module (``import ... as``
followed by an attribute) or under an alias of a direct import. Only a
module-level import binds a name for resolving a base. The checker
computes the hierarchy first, then the set of modules in ``src/cairn`` that
define a class in it (the store module among them), then refuses an import
inside a function or class of any of those modules or from one (``import
m``, ``import m as n``, ``from package import m`` or ``from m import ...``)
or a relative one, naming the file, the line and the name, whether or not
the module also binds that name; so does one that binds a name the module
binds to a store exception or to the store module. That order is sound: once
no nested import can reach a module defining a store exception, a nested
import cannot bring a store exception into scope under any name, so the
module-level view the hierarchy was computed from is complete. A class
with a base that resolves to one of these and another base the checker
cannot trace (a call, a subscript, or a name neither imported, defined as a
class nor built in) fails the test, naming the file. Catching ``Exception``
or ``BaseException`` is outside the rule as the plan states it, and such a
handler is not found.

A handler is identified by its file, the qualified name of its function
(``<module>`` outside one) and the ordinal of its ``try`` in that function,
in source order, a nested function's counted apart. ``INVENTORY`` maps each
to one classification, a reason a reviewer read in the code, and the digest
of the code that reason rests on:

* ``attempt``: the statements that can raise the failure run inside ``with
  <connection>.attempt():`` on the same connection. This is the only fact
  the checker verifies, from the syntax: every ``execute`` and
  ``executemany`` in the ``try`` body is inside an ``attempt()`` whose
  receiver is the same expression, compared as text, and there is one.
* ``leaves``: the handler leaves the failed transaction or savepoint scope.
* ``propagates``: the handler only re-raises, or raises without touching
  the connection.
* ``row_decode``: the handler recovers only from a failure to decode or
  parse a returned result: StoreError raised while decoding it, or a
  ValueError or CatalogueStorageError raised while parsing its values. The
  statement succeeded and the transaction remains usable.

The digest is the first 16 hex digits of the SHA-256 of the exact source
text of the whole ``try`` statement, its body, handlers, ``else`` and
``finally``: the file's lines from the statement's first line to its last,
verbatim, each with its own leading indentation, its comments and its line
ending, CRLF normalised to LF and nothing else changed. ``ast`` only finds
the span; nothing is parsed or tokenised to compute the digest, so it does
not depend on the Python version. Any change to those lines moves the
digest, comments, blank lines and re-indentation included, and that is
intended: it is the prompt to re-read the handler and re-pin it. Only the
statement's position in the file does not. The test recomputes each digest;
a mismatch fails naming the site. A digest
change is a prompt to re-read the handler, re-review its entry and re-pin
it, not a failure of the code.

A handler not in the table, or an entry with no handler, fails the test,
naming the site.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import textwrap
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
STORE = SRC / "cairn" / "catalogue" / "store.py"
PROPOSALS = "cairn/authority/proposals.py"
STATEMENTS = frozenset({"execute", "executemany"})
CLASSIFICATIONS = frozenset({"attempt", "leaves", "propagates", "row_decode"})


@dataclass(frozen=True, order=True)
class Site:
    path: str
    function: str
    ordinal: int

    def __str__(self) -> str:
        return f"{self.path} {self.function} try {self.ordinal}"


def _catalogue(path: str, function: str, ordinal: int = 1) -> Site:
    return Site(f"cairn/catalogue/{path}", function, ordinal)


_PROPAGATES_VERIFIER = "the handler is one raise of the verifier's own error"
_RECORDS = (
    "the handler only records the error, which _exchange raised after "
    "finishing the connection; it is raised after the handler"
)

INVENTORY: dict[Site, tuple[str, str, str]] = {
    Site("cairn/authority/memory.py", "CairnMemory._prepare_provenance", 1): (
        "row_decode",
        "only store_value_unreadable from result decoding, and the parse "
        "errors ValueError and CatalogueStorageError, are deferred to the "
        "affected fact's rendering; other store failures propagate",
        "61816b726f003c92",
    ),
    Site("cairn/authority/memory_pages.py", "CairnMemoryPages._assemble", 1): (
        "row_decode",
        "only store_value_unreadable from result decoding, and the parse "
        "errors ValueError and CatalogueStorageError, restart lazy assembly "
        "on the same read; other store failures propagate",
        "ecddd1575ee82cf6",
    ),
    Site("cairn/bootstrap/procedures.py", "_insert_principal", 1): (
        "attempt",
        "the principal insert runs inside with transaction.attempt()",
        "1a821b2da2e33dc7",
    ),
    Site(PROPOSALS, "CairnProposals._mutate.mutation", 1): (
        "attempt",
        "both decision inserts run inside with tx.attempt()",
        "77e93be65d2ce552",
    ),
    Site(PROPOSALS, "CairnProposals.accept.record", 1): (
        "attempt",
        "the acceptance insert runs inside with tx.attempt()",
        "042f140508d65a70",
    ),
    Site("cairn/authority/retrieval.py", "retrieve", 1): (
        "propagates",
        "an outage found by the index's search is re-raised; the index's read "
        "has closed",
        "f24ff910e0c6a1cb",
    ),
    Site("cairn/authority/retrieval.py", "retrieve", 2): (
        "leaves",
        "the reconciliation read has closed when the handler runs; an outage "
        "is re-raised, any other failure becomes a refusal that carries it",
        "173d613737eb859b",
    ),
    Site("cairn/authority/retrieval.py", "_disclose", 1): (
        "leaves",
        "read D has closed when the handler runs; an outage is re-raised, any "
        "other failure becomes a refusal that carries it, which retrieve "
        "raises after attempting the DENY",
        "8cfeb9a1fb7a53a5",
    ),
    Site("cairn/authority/retrieval.py", "_disclose", 2): (
        "leaves",
        "the handler re-raises an outage, else returns a refusal from read D "
        "without another statement; the read closes before retrieve writes "
        "the DENY",
        "ecf16cd68f170aeb",
    ),
    Site("cairn/operations/derive_descriptors.py", "_body", 1): (
        "row_decode",
        "only store_value_unreadable, raised while the fetched body is "
        "decoded, makes the fact unreadable to the pass, outside the read "
        "block; other store failures propagate",
        "0ce1243c87c88f60",
    ),
    Site("cairn/projection/pg_index.py", "PostgresIndex.search", 1): (
        "propagates",
        "an outage is re-raised as itself; the search's read has closed",
        "c0bfa994db9c11ce",
    ),
    _catalogue("postgres_store.py", "_Connection._run"): (
        "propagates",
        _RECORDS,
        "e201d5eb875975b9",
    ),
    _catalogue("postgres_store.py", "_Connection._logged"): (
        "propagates",
        "the handler only notes that the log append failed; store_log_failed "
        "is raised after it, and no statement is sent",
        "97fc56d583dbe9ec",
    ),
    _catalogue("postgres_store.py", "_WriteConnection._control"): (
        "propagates",
        _RECORDS,
        "c706d5de7b34021c",
    ),
    _catalogue("postgres_store.py", "_WriteConnection.attempt"): (
        "leaves",
        "attempt() itself: the handler rolls back to and releases the "
        "savepoint the try's body ran under, ending that part, and re-raises",
        "1f20e4d983ce2954",
    ),
    _catalogue("postgres_store.py", "PostgresStore._resolve_utf8", 2): (
        "leaves",
        "the handler records the message; the finally closes the lookup's "
        "own connection, and the failure is raised after",
        "da92dd1c9850cf6a",
    ),
    _catalogue("postgres_store.py", "PostgresStore._admit"): (
        "propagates",
        _RECORDS,
        "7c40170c14680a55",
    ),
    _catalogue("postgres_store.py", "PostgresStore._abandon"): (
        "leaves",
        "the try holds only the rollback of a transaction _admit refuses; a "
        "rollback that could not be sent has finished the connection, and "
        "_admit raises its refusal after the call either way",
        "bf37288a75ee361d",
    ),
    _catalogue("postgres_store.py", "_WriteConnection.still_owned"): (
        "propagates",
        _RECORDS,
        "a36213d8570de3d0",
    ),
    _catalogue("postgres_store.py", "PostgresStore.reachable", 2): (
        "leaves",
        "the try holds at most one SELECT 1 outside any transaction; the "
        "exchange has closed a connection that failed, the finally returns "
        "it to the pool, which discards it, and the probe answers False",
        "b5aac2d44f79743d",
    ),
    _catalogue("postgres_store.py", "PostgresStore._checkin"): (
        "leaves",
        "the handler clears any driver traceback and closes the connection, "
        "which the pool then discards",
        "bdc70af025d55b37",
    ),
    _catalogue("transactions.py", "CatalogueTransactions.mutate_idempotent", 3): (
        "propagates",
        "the try encloses the commit alone; the handler re-raises what the "
        "store says of a commit that did not happen, and the outer handler "
        "rolls back",
        "3fa56a69bd3a2765",
    ),
    _catalogue("transactions.py", "CatalogueTransactions._resolve_commit_ambiguity"): (
        "leaves",
        "the try encloses the whole with self._store.resolve() block, so a "
        "failure inside has left it and the store has ended the resolution's "
        "transaction; the handler does nothing, and commit_outcome_unknown "
        "is raised after it",
        "8f62d8c7775f2eb1",
    ),
    # The custody checkpoint: a server's start, before it serves.
    _catalogue("verification.py", "_checkpoint_digests"): (
        "propagates",
        _PROPAGATES_VERIFIER,
        "a2a855d0486a9294",
    ),
    _catalogue("custody_checkpoint.py", "write_custody_checkpoints"): (
        "propagates",
        "the try holds only execute_compound, whose write block has exited "
        "when a handler runs; each handler raises, and the start is refused",
        "b5e3711e10225cf4",
    ),
    _catalogue("verification.py", "_verify_store"): (
        "propagates",
        "the try checks coverage with the configured recipe after the custody "
        "snapshot closes. The handlers raise without touching a connection",
        "51333f856508b783",
    ),
    _catalogue("verification.py", "rebuild_scope_index_store"): (
        "propagates",
        "the handler is one raise of VerificationError; the with block it "
        "encloses has already ended",
        "85a2e44a698caeab",
    ),
    _catalogue("postgres_verifier.py", "check_engine"): (
        "propagates",
        "the handler is one raise of the engine check's own error; the "
        "failure it maps was recorded by the engine phase, whose connection "
        "is already closed",
        "b0b71a18ae0caa35",
    ),
    _catalogue("postgres_verifier.py", "confirm_owned"): (
        "propagates",
        "the handler only records why the lease could not be sampled, on a "
        "connection owned_now() borrowed and has returned; "
        "PostgresUnavailable is raised after it",
        "08e02edaea08fd13",
    ),
    _catalogue("postgres_verifier.py", "confirm_owned_write"): (
        "propagates",
        "the handler only records the failure, which still_owned() has "
        "already recorded on the write connection; PostgresUnavailable is "
        "raised after it and the rebuild rolls back",
        "b5c3ebb5b92ae242",
    ),
    _catalogue("postgres_verifier.py", "_entered"): (
        "propagates",
        "the handlers record the refusal of a block entry that left no "
        "transaction open and clear any driver traceback; "
        "PostgresUnavailable is raised after them",
        "a83ea7a2bc1f6fa4",
    ),
    _catalogue("verification.py", "_verify_superseding_command", 2): (
        "propagates",
        _PROPAGATES_VERIFIER,
        "367bf09fb4ee4cca",
    ),
    _catalogue("verification.py", "_verify_migrations", 2): (
        "propagates",
        _PROPAGATES_VERIFIER,
        "dcc5faa96a35389e",
    ),
    # Damage that a check has found goes before a read that did not finish.
    _catalogue("verification.py", "_found_first"): (
        "propagates",
        _PROPAGATES_VERIFIER,
        "d1033704bd11c3ed",
    ),
    # The session and the proposal phase.
    **{
        _catalogue("verification.py", "_verify_connection", ordinal): (
            "propagates",
            _PROPAGATES_VERIFIER,
            digest,
        )
        for ordinal, digest in ((1, "ce76ceae25479f24"), (2, "201f30f58e4acf8d"))
    },
    # Each maps a timeout to catalogue_unavailable first, then raises the
    # phase's code.
    **{
        _catalogue("verification.py", function): (
            "propagates",
            _PROPAGATES_VERIFIER,
            digest,
        )
        for function, digest in {
            "_verify_identity": "b3d82415bbd20641",
            "_scope_projected": "84d09a09a0cdb2cc",
            "_verify_heads": "1dda51747bd0f06b",
            "_verify_superseding_command": "332dcd5db43707f5",
            "_verify_principals": "094d91647a04732c",
            "_verify_credentials": "6e8d464237aae06f",
            "_verify_grants": "aa2fdcdbe6c56a00",
            "_verify_credential_revocations": "c64285214d3f5285",
            "_verify_grant_revocations": "901dcbcde5e36e84",
            # Recall v2's descriptor tables (slice S2), PostgreSQL only.
            "_verify_descriptors": "568ba0c49b2f2ea5",
            "_verify_derived_descriptors": "d6bb2a87c3777b9c",
            # PostgreSQL's custody reads (slice 5).
            "_paged_evidence_outbox": "52b3e1ef8a469028",
            "_verify_attic_payloads": "5192dfb387b0e3b4",
            "_verify_outbox_unique": "78f486744daf929c",
            "_verify_copies_agree": "f92c3f24367885e8",
            "_verify_custody_held": "9e11b0506c814793",
            "_verify_custody_batch": "88ad6252a4e5d321",
            "_verify_checkpoint": "f29965ba0973957e",
            "verify_written_checkpoint": "368b06f4de1150a4",
            "_verify_text_hashes": "85273f2ec011d53a",
            "_other_reasons": "8c9cd7fd3106cb76",
        }.items()
    },
    _catalogue("verification.py", "_pages"): (
        "propagates",
        "the handler re-raises, or raises the caller's own finding for the read",
        "e17b2cdc9f710ef6",
    ),
    _catalogue("verification.py", "_rebuild_scope_index"): (
        "propagates",
        "each handler only raises: a VerificationError of the rebuild's "
        "own goes on unchanged; a LeaseError becomes VerificationError, "
        "instance_mismatch as itself and any other as catalogue_unavailable "
        "with its closed detail (re-read 1 December 2026); a "
        "store failure becomes catalogue_unavailable; the store call it encloses has "
        "already closed its connection, and the finally only releases the "
        "owner, the store's pool and then the lease",
        "7a5d512baab78a18",
    ),
    # The search repair after custody (slice 5, design note 5).
    Site("cairn/evidence/pg_attic.py", "PostgresAttic._index", 1): (
        "leaves",
        "the try holds only the call of _vector_limited, whose read block has "
        "ended when the handler runs; the handler returns the row's outcome",
        "c646c94e7e52697e",
    ),
    Site("cairn/evidence/pg_attic.py", "PostgresAttic._index", 2): (
        "leaves",
        "the try holds only execute_compound, whose write block has exited "
        "when a handler runs, rolled back, or for commit_outcome_unknown "
        "perhaps already committed; each handler returns the outcome",
        "68d24375f20abffa",
    ),
    Site("cairn/evidence/pg_attic.py", "_vector_limited", 1): (
        "leaves",
        "the handler sends nothing: it returns, which ends the read block, "
        "or re-raises",
        "53cfb242f21b50c1",
    ),
    # The verifier's search check, cairn verify only (slice 5, PR 5.5c).
    Site("cairn/evidence/pg_attic.py", "_vector_agrees", 1): (
        "leaves",
        "the handler sends nothing: it returns, which ends the read block, "
        "or re-raises",
        "5ead29ac7cdbdd0e",
    ),
    _catalogue("verification.py", "_verify_attic_search"): (
        "leaves",
        "every read block the try opens has ended when the handler runs; it "
        "re-raises a statement the store refused unsent and returns the "
        "incomplete check for any other, sending nothing (the StoreFenced "
        "handler beside it raises catalogue_unavailable)",
        "59fc18e7553dbfff",
    ),
    _catalogue("verification.py", "_verify_index_coverage"): (
        "leaves",
        "the space check and the coverage audit leave their reads before "
        "any handler runs. The handlers map StoreFenced to catalogue_unavailable, "
        "re-raise StatementRefused and report a space mismatch as rebuild required. "
        "Other caught failures leave the check incomplete. No handler sends SQL",
        "91a18b194f28254b",
    ),
}


# --- The checker -----------------------------------------------------------------


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


_STORE_MODULE = "cairn.catalogue.store"


def _of_modules(
    node: ast.Import | ast.ImportFrom, alias: ast.alias, modules: frozenset[str]
) -> bool:
    """Whether the import of ``alias`` is of one of ``modules`` or from one.
    A relative import counts as one: the checker does not resolve packages,
    and ``src`` writes every such import absolutely."""
    if isinstance(node, ast.Import):
        return alias.name in modules
    if node.level:
        return True
    module = f"{node.module}.{alias.name}" if node.module else alias.name
    return node.module in modules or module in modules


def _module(path: str) -> str:
    """The dotted module name of a path relative to ``src``."""
    parts = path.removesuffix(".py").split("/")
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(
    tree: ast.Module, modules: frozenset[str] = frozenset({_STORE_MODULE})
) -> tuple[dict[str, str], list[str], list[str]]:
    """Each name a module-level import binds in the tree, to the name it
    imports: ``from m import A as B`` binds ``B`` to ``A``, ``import m as
    n`` binds ``n`` to ``m``; each name an import inside a function or
    class binds; and, as ``<line>: <name>``, each of those local imports
    that is of one of ``modules`` or from one, or relative."""
    bound: dict[str, str] = {}
    local: list[str] = []
    store: list[str] = []
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def visit(node: ast.AST, nested: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ImportFrom | ast.Import):
                for alias in child.names:
                    name = alias.asname or alias.name.split(".")[0]
                    if nested:
                        local.append(name)
                        if _of_modules(child, alias, modules):
                            store.append(f"{child.lineno}: {name}")
                    else:
                        bound[name] = alias.name
            visit(child, nested or isinstance(child, scopes))

    visit(tree, False)
    return bound, local, store


def _imported(tree: ast.Module) -> dict[str, str]:
    """The module-level import bindings of the tree: only these resolve a
    class base."""
    return _imports(tree)[0]


def _resolved(base: ast.expr, bound: dict[str, str], defined: set[str]) -> str | None:
    """The class name a base resolves to, or None where it cannot be traced:
    a name through its import alias, an attribute on an imported module by
    its attribute."""
    if isinstance(base, ast.Name):
        traced = base.id in bound or base.id in defined or hasattr(builtins, base.id)
        return bound.get(base.id, base.id) if traced else None
    if isinstance(base, ast.Attribute):
        root = base.value
        while isinstance(root, ast.Attribute):
            root = root.value
        return base.attr if isinstance(root, ast.Name) and root.id in bound else None
    return None


def store_errors(store: ast.Module, trees: dict[str, ast.Module]) -> frozenset[str]:
    """``StoreError``, the classes store.py derives from it, and every class
    in the trees deriving from one, by name, its bases resolved through
    direct imports. A class with a base resolving to one of them and a base
    that cannot be traced fails, naming its file. Only then, with the
    hierarchy known, an import inside a function or class of a module that
    defines one of them, or from one, fails, naming the file, the line and
    the name: the hierarchy is computed from module-level imports alone, and
    this refusal is what makes that view complete, since no nested import
    can then bring a store exception into scope under any name."""
    assert any(
        isinstance(node, ast.ClassDef) and node.name == "StoreError"
        for node in store.body
    )
    every = {"cairn/catalogue/store.py": store, **trees}
    classes = [
        (path, _imported(tree), node)
        for path, tree in every.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    ]
    defined = {node.name for _, _, node in classes}
    found = {"StoreError"}
    changed = True
    while changed:
        changed = False
        for _, bound, node in classes:
            if node.name not in found and any(
                _resolved(base, bound, defined) in found for base in node.bases
            ):
                found.add(node.name)
                changed = True
    unresolved = [
        f"{path}: class {node.name}({ast.unparse(base)})"
        for path, bound, node in classes
        if any(
            isinstance(part, ast.Name | ast.Attribute)
            and _resolved(part, bound, defined) in found
            for whole in node.bases
            for part in ast.walk(whole)
        )
        for base in node.bases
        if _resolved(base, bound, defined) is None
    ]
    assert not unresolved, f"the checker cannot resolve the ancestry of {unresolved}"
    defining = frozenset(
        _module(path) for path, _, node in classes if node.name in found
    )
    nested = [
        f"{path}:{where}"
        for path, tree in every.items()
        for where in _imports(tree, defining)[2]
    ]
    assert not nested, (
        f"an import inside a function or class is of a module defining a store "
        f"exception or from it: {nested}"
    )
    ambiguous = [
        f"{path}: {name}"
        for path, tree in every.items()
        for bound, local, _ in [_imports(tree)]
        for name in local
        if name in bound
        and (bound[name] in found or bound[name].split(".")[-1] == "store")
    ]
    assert not ambiguous, (
        f"a local import rebinds a module-level alias of a store exception "
        f"or of the store module: {ambiguous}"
    )
    return frozenset(found)


def _aliases(tree: ast.Module, classes: frozenset[str]) -> frozenset[str]:
    return frozenset(
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname is not None and alias.name in classes
    )


def _catches(node: ast.expr | None, names: frozenset[str]) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Tuple):
        return any(_catches(element, names) for element in node.elts)
    return _name(node) in names


def handlers(
    tree: ast.Module, path: str, classes: frozenset[str]
) -> Iterator[tuple[Site, ast.Try | ast.TryStar]]:
    """Each handler catching one of ``classes``, with its site and try."""
    names = classes | _aliases(tree, classes)
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def visit(
        node: ast.AST, function: str, count: list[int]
    ) -> Iterator[tuple[Site, ast.Try | ast.TryStar]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, scopes):
                inner = (
                    child.name
                    if function == "<module>"
                    else (f"{function}.{child.name}")
                )
                yield from visit(child, inner, [0])
                continue
            if isinstance(child, ast.Try | ast.TryStar):
                count[0] += 1
                site = Site(path, function, count[0])
                for handler in child.handlers:
                    if _catches(handler.type, names):
                        yield site, child
            yield from visit(child, function, count)

    yield from visit(tree, "<module>", [0])


def attempted(body: list[ast.stmt]) -> tuple[int, list[str]]:
    """The statements in ``body`` inside ``with <r>.attempt():`` on their
    own receiver ``r``, counted, and the others, as text."""
    inside = 0
    outside: list[str] = []

    def visit(node: ast.AST, covered: frozenset[str]) -> None:
        nonlocal inside
        if isinstance(node, ast.With | ast.AsyncWith):
            names = set(covered)
            for item in node.items:
                visit(item.context_expr, covered)
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "attempt"
                    and not call.args
                    and not call.keywords
                ):
                    names.add(ast.unparse(call.func.value))
            for statement in node.body:
                visit(statement, frozenset(names))
            return
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in STATEMENTS
        ):
            if ast.unparse(node.func.value) in covered:
                inside += 1
            else:
                outside.append(ast.unparse(node.func))
        for child in ast.iter_child_nodes(node):
            visit(child, covered)

    for statement in body:
        visit(statement, frozenset())
    return inside, outside


def _attempt_holds(node: ast.Try | ast.TryStar) -> bool:
    inside, outside = attempted(node.body)
    return inside > 0 and not outside


@cache
def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text("utf-8")
        for path in sorted((SRC / "cairn").rglob("*.py"))
    }


@cache
def _trees() -> dict[str, ast.Module]:
    return {path: ast.parse(source) for path, source in _sources().items()}


@cache
def _classes() -> frozenset[str]:
    return store_errors(ast.parse(STORE.read_text("utf-8")), _trees())


def _found(
    trees: dict[str, ast.Module],
) -> dict[Site, ast.Try | ast.TryStar]:
    found: dict[Site, ast.Try | ast.TryStar] = {}
    for path, tree in trees.items():
        for site, node in handlers(tree, path, _classes()):
            assert site not in found, f"two handlers of one try catch it: {site}"
            found[site] = node
    return found


def _unmet(trees: dict[str, ast.Module]) -> list[str]:
    found = _found(trees)
    return [
        str(site)
        for site, (classification, _, _) in INVENTORY.items()
        if classification == "attempt" and not _attempt_holds(found[site])
    ]


def digest(source: str, node: ast.stmt) -> str:
    """The first 16 hex digits of the SHA-256 of the file's lines from the
    statement's first to its last, verbatim, each ending in LF once CRLF is
    normalised; ``ast`` gives only the span."""
    assert node.end_lineno is not None
    lines = source.replace("\r\n", "\n").split("\n")[node.lineno - 1 : node.end_lineno]
    text = "".join(f"{line}\n" for line in lines)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _unpinned(trees: dict[str, ast.Module], sources: dict[str, str]) -> list[str]:
    found = _found(trees)
    return [
        f"{site}: the try's digest is {now}, pinned {pinned}; re-read the "
        "handler, re-review its entry and re-pin it"
        for site, (_, _, pinned) in INVENTORY.items()
        if site in found and (now := digest(sources[site.path], found[site])) != pinned
    ]


# --- In src -------------------------------------------------------------------------


def test_every_handler_in_src_is_in_the_reviewed_inventory() -> None:
    assert {
        "StoreConstraintViolation",
        "StoreImmutableViolation",
        "StatementRefused",
    } <= _classes()
    found = _found(_trees())
    assert sorted(map(str, found.keys() - INVENTORY.keys())) == []
    assert sorted(map(str, INVENTORY.keys() - found.keys())) == []
    assert all(
        classification in CLASSIFICATIONS and reason
        for classification, reason, _ in INVENTORY.values()
    )
    counts = Counter(classification for classification, _, _ in INVENTORY.values())
    assert counts == {"attempt": 3, "leaves": 15, "propagates": 44, "row_decode": 3}
    assert _unmet(_trees()) == []
    assert _unpinned(_trees(), _sources()) == []


class _ExecuteBeforeRaise(ast.NodeTransformer):
    """Inserts ``connection.execute("SELECT 1")`` before the re-raise of
    each ``except StoreError`` handler within one function, and records
    where, so that the source can be changed to match."""

    STATEMENT = 'connection.execute("SELECT 1")'

    def __init__(self, function: str) -> None:
        self._function = function
        self.inserted = 0
        self.at: list[tuple[int, int]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        if node.name == self._function:
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.ExceptHandler)
                    and child.type is not None
                    and ast.unparse(child.type) == "StoreError"
                    and isinstance(child.body[-1], ast.Raise)
                ):
                    statement = ast.parse(self.STATEMENT).body[0]
                    raised = child.body[-1]
                    self.at.append((raised.lineno, raised.col_offset))
                    child.body.insert(len(child.body) - 1, statement)
                    self.inserted += 1
        return node


def test_a_statement_before_a_propagating_re_raise_unpins_it() -> None:
    path = "cairn/catalogue/verification.py"
    trees, sources = dict(_trees()), dict(_sources())
    mutation = _ExecuteBeforeRaise("_verify_heads")
    mutation.visit(ast.parse(sources[path]))
    assert mutation.inserted == 1
    ((line, column),) = mutation.at
    lines = sources[path].splitlines(keepends=True)
    lines.insert(line - 1, " " * column + mutation.STATEMENT + "\n")
    sources[path] = "".join(lines)
    trees[path] = ast.parse(sources[path])
    unpinned = _unpinned(trees, sources)
    assert [message.split(":")[0] for message in unpinned] == [
        str(_catalogue("verification.py", "_verify_heads"))
    ]
    assert "re-review its entry" in unpinned[0]


def test_a_re_raise_indented_into_the_preceding_if_unpins_it() -> None:
    """An indentation-only change that moves the re-raise of PostgreSQL's
    ``attempt()`` into the ``if`` before it changes what the handler does
    and is reported at exactly that site."""
    path = "cairn/catalogue/postgres_store.py"
    trees, sources = dict(_trees()), dict(_sources())
    (attempt,) = (
        child
        for node in trees[path].body
        if isinstance(node, ast.ClassDef) and node.name == "_WriteConnection"
        for child in node.body
        if isinstance(child, ast.FunctionDef) and child.name == "attempt"
    )
    (handler,) = (
        child
        for child in ast.walk(attempt)
        if isinstance(child, ast.ExceptHandler)
        and child.type is not None
        and ast.unparse(child.type) == "BaseException"
    )
    preceding, raised = handler.body[-2:]
    assert isinstance(preceding, ast.If) and isinstance(raised, ast.Raise)
    lines = sources[path].splitlines(keepends=True)
    lines[raised.lineno - 1] = "    " + lines[raised.lineno - 1]
    sources[path] = "".join(lines)
    trees[path] = ast.parse(sources[path])
    assert ast.dump(trees[path]) != ast.dump(_trees()[path])
    unpinned = _unpinned(trees, sources)
    assert [message.split(":")[0] for message in unpinned] == [
        str(_catalogue("postgres_store.py", "_WriteConnection.attempt"))
    ]


_MULTILINE = '''\
def f(tx):
    try:
        tx.execute(
            """
            SELECT 1
            """
        )
    except StoreError:
        raise
'''


def test_a_try_moved_one_level_deeper_moves_its_multiline_string_digest() -> None:
    """No pinned ``try`` holds a multiline string, so a synthetic one: moved
    under an ``if`` and re-indented uniformly, its string gains four spaces
    on each continuation line, and its digest moves."""
    head, rest = _MULTILINE.split("\n", 1)
    moved = f"{head}\n    if True:\n{textwrap.indent(rest, '    ')}"
    (before, after) = (
        [
            (node, digest(source, node))
            for _, node in handlers(ast.parse(source), "<case>", _classes())
        ]
        for source in (_MULTILINE, moved)
    )
    ((tried, pinned),), ((retried, now),) = before, after
    strings = [
        [
            child.value
            for child in ast.walk(node)
            if isinstance(child, ast.Constant) and isinstance(child.value, str)
        ]
        for node in (tried, retried)
    ]
    assert strings == [
        ["\n            SELECT 1\n            "],
        ["\n                SELECT 1\n                "],
    ]
    assert now != pinned


def test_a_comment_in_a_pinned_try_unpins_it() -> None:
    path = "cairn/catalogue/verification.py"
    site = _catalogue("verification.py", "_verify_heads")
    trees, sources = dict(_trees()), dict(_sources())
    node = _found(trees)[site]
    lines = sources[path].splitlines(keepends=True)
    body = node.body[0]
    lines.insert(body.lineno - 1, " " * body.col_offset + "# a comment\n")
    sources[path] = "".join(lines)
    trees[path] = ast.parse(sources[path])
    assert ast.dump(trees[path]) == ast.dump(_trees()[path])
    unpinned = _unpinned(trees, sources)
    assert [message.split(":")[0] for message in unpinned] == [str(site)]


class _WithoutAttempt(ast.NodeTransformer):
    """Replaces ``with <x>.attempt():`` by its body, within one function."""

    def __init__(self, function: str) -> None:
        self._function = function
        self._inside = False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        was = self._inside
        self._inside = was or node.name == self._function
        self.generic_visit(node)
        self._inside = was
        return node

    def visit_With(self, node: ast.With) -> ast.AST | list[ast.stmt]:
        self.generic_visit(node)
        call = node.items[0].context_expr
        if (
            self._inside
            and len(node.items) == 1
            and isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "attempt"
        ):
            return node.body
        return node


@pytest.mark.parametrize("function", ["mutation", "record"])
def test_either_real_site_fails_without_its_attempt(function: str) -> None:
    trees = dict(_trees())
    source = (SRC / PROPOSALS).read_text("utf-8")
    stripped = _WithoutAttempt(function).visit(ast.parse(source))
    trees[PROPOSALS] = ast.fix_missing_locations(stripped)
    qualified = {
        "mutation": "CairnProposals._mutate.mutation",
        "record": "CairnProposals.accept.record",
    }[function]
    assert _unmet(trees) == [str(Site(PROPOSALS, qualified, 1))]


# --- The checker's own cases ----------------------------------------------------------


def _sites(source: str) -> list[Site]:
    tree = ast.parse(textwrap.dedent(source))
    return [site for site, _ in handlers(tree, "<case>", _classes())]


_BODY = 'tx.execute("INSERT INTO t VALUES (?)", (1,))'


def _handler(caught: str, prelude: str = "") -> str:
    return f"{prelude}\ndef f(tx):\n    try:\n        {_BODY}\n    except {caught}:\n        pass\n"


@pytest.mark.parametrize(
    ("source", "count"),
    [
        (_handler("StoreConstraintViolation"), 1),
        (_handler("(KeyError, StoreConstraintViolation)"), 1),
        (_handler("StoreError"), 1),
        (_handler("StatementRefused"), 1),
        (_handler("store.StoreImmutableViolation"), 1),
        (_handler("E", "from cairn.catalogue.store import StoreError as E"), 1),
        (_handler("Exception"), 0),
        (_handler("BaseException"), 0),
        (_handler("KeyError"), 0),
    ],
    ids=[
        "direct",
        "tuple",
        "parent",
        "subclass",
        "through-a-module",
        "aliased-import",
        "exception-is-outside",
        "base-exception-is-outside",
        "other",
    ],
)
def test_handlers_are_found(source: str, count: int) -> None:
    assert len(_sites(source)) == count


def _hierarchy(source: str) -> frozenset[str]:
    return store_errors(
        ast.parse(STORE.read_text("utf-8")),
        {"<case>": ast.parse(textwrap.dedent(source))},
    )


@pytest.mark.parametrize(
    "source",
    [
        "from cairn.catalogue.store import StoreError as Base\nclass X(Base): pass",
        "import cairn.catalogue.store as s\nclass X(s.StoreError): pass",
        "from cairn.catalogue import store as s\nclass X(s.StoreConstraintViolation): pass",
    ],
    ids=["from-import-as", "import-as-attribute", "module-alias-attribute"],
)
def test_an_aliased_base_makes_a_subclass(source: str) -> None:
    assert "X" in _hierarchy(source)


@pytest.mark.parametrize(
    "bases",
    ["make(Base)", "Wrapped[Base]", "Base, Untraced"],
    ids=["call", "subscript", "untraced-name"],
)
def test_an_unresolvable_base_of_a_store_exception_is_refused(bases: str) -> None:
    source = (
        f"from cairn.catalogue.store import StoreError as Base\nclass X({bases}): pass"
    )
    with pytest.raises(AssertionError, match="<case>: class X"):
        _hierarchy(source)


@pytest.mark.parametrize(
    "source",
    [
        "from cairn.catalogue.store import StoreError as Base\n"
        "def f():\n    import json as Base\nclass X(Base): pass",
        "from cairn.catalogue.store import StoreError as Base\n"
        "class Y:\n    from json import JSONDecodeError as Base\nclass X(Base): pass",
        "import cairn.catalogue.store as s\n"
        "def f():\n    import json as s\nclass X(s.StoreError): pass",
    ],
    ids=["function-local", "class-local", "store-module"],
)
def test_a_local_import_rebinding_a_store_alias_is_refused(source: str) -> None:
    with pytest.raises(AssertionError, match=r"\['<case>: (Base|s)'\]"):
        _hierarchy(source)


@pytest.mark.parametrize(
    ("source", "where"),
    [
        (
            "def f():\n"
            "    from cairn.catalogue.store import StoreError as Base\n"
            "    class X(Base): pass\n"
            "    try:\n        pass\n    except X:\n        pass",
            "2: Base",
        ),
        ("class Y:\n    import cairn.catalogue.store as s", "2: s"),
        ("def f():\n    from cairn.catalogue import store", "2: store"),
        ("def f():\n    from .store import StoreError as Base", "2: Base"),
        ("def f():\n    from . import store", "2: store"),
    ],
    ids=[
        "local-only-alias",
        "class-local-module",
        "function-local-module",
        "relative-name",
        "relative-module",
    ],
)
def test_a_local_import_of_the_store_is_refused(source: str, where: str) -> None:
    with pytest.raises(AssertionError, match=rf"\['<case>:{where}'\]"):
        _hierarchy(source)


def _hierarchy_in_src(source: str) -> frozenset[str]:
    return store_errors(
        ast.parse(STORE.read_text("utf-8")),
        {**_trees(), "<case>": ast.parse(textwrap.dedent(source))},
    )


def test_the_modules_defining_a_store_exception_are_refused_locally() -> None:
    trees = _trees()
    defining = {
        _module(path)
        for path, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name in _classes()
    }
    assert defining == {
        "cairn.catalogue.paged_reads",
        "cairn.catalogue.store",
        "cairn.catalogue.pg_statements",
    }
    assert [
        f"{path}:{where}"
        for path, tree in trees.items()
        for where in _imports(tree, frozenset(defining))[2]
    ] == []


def test_a_local_import_of_a_module_defining_none_is_not_refused() -> None:
    source = (
        "from cairn.catalogue.store import StoreError as Base\n"
        "def f():\n    from cairn.catalogue import audit\n"
        "    from cairn.catalogue.audit import Scope\n"
        "class X(Base): pass"
    )
    assert "X" in _hierarchy_in_src(source)


def test_a_local_import_of_an_unrelated_name_is_not_refused() -> None:
    source = (
        "from cairn.catalogue.store import StoreError as Base\n"
        "def f():\n    import json as other\nclass X(Base): pass"
    )
    assert "X" in _hierarchy(source)


def test_an_unresolvable_base_elsewhere_is_not_refused() -> None:
    assert "X" not in _hierarchy("class X(make(Untraced)): pass")


def test_a_site_is_its_file_function_and_try_ordinal() -> None:
    source = """
    try:
        pass
    except StoreError:
        pass

    class C:
        def m(self, tx):
            try:
                pass
            except KeyError:
                pass
            try:
                pass
            except StoreError:
                pass

            def inner():
                try:
                    pass
                except StoreConstraintViolation:
                    pass
    """
    assert _sites(source) == [
        Site("<case>", "<module>", 1),
        Site("<case>", "C.m", 2),
        Site("<case>", "C.m.inner", 1),
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (f"with tx.attempt():\n    {_BODY}", (1, [])),
        (
            "with self.first.attempt():\n"
            "    self.second.execute('INSERT INTO t VALUES (1)')",
            (0, ["self.second.execute"]),
        ),
        (f"with other.attempt():\n    {_BODY}", (0, ["tx.execute"])),
        (_BODY, (0, ["tx.execute"])),
    ],
    ids=["same-receiver", "distinct-attributes", "another-name", "no-attempt"],
)
def test_an_attempt_covers_only_its_own_receiver(
    body: str, expected: tuple[int, list[str]]
) -> None:
    assert attempted(ast.parse(body).body) == expected
