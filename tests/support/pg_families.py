"""The dynamic statement families (plan slice 3, PR C, addendum point 1: a
statement built from a table name or an optional clause is one shape per
text it can take). Never imported by ``src/``.

The capture registers only the shapes the suite happens to issue. For the
sites that build their SQL from a fixed set of table names or from optional
clauses, that is not enough: a member no test reaches would be refused on
PostgreSQL. So each family is enumerated here from the code itself, and the
tool's ``generate`` registers every member, at its producer site, beside
the captured shapes.

How each family is enumerated: the fixed set is taken from the code, by
importing the constant or annotation the site draws on, or, where the set
is a literal written inside a function, by reading that literal from the
syntax tree. The text is then produced by the code: the real function is
called on a recording connection, whose caller's frame gives the producer
site as the capture would, or, for a loop inside a large method, the site's
own f-string is evaluated with each member, the site being the call that
holds it. Nothing here restates a table name.

Which sites are dynamic is read from the syntax tree (``dynamic_sites``): a
site call whose SQL argument is an f-string with a replacement field, a
concatenation with a non-literal operand, or a name the function binds to
one. Each is a family here or is listed in ``EXEMPT`` with its reason.
"""

from __future__ import annotations

import ast
import sys
import typing
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import cairn.authority.memory as memory
import cairn.authority.proposals as proposals
import cairn.authority.retrieval as retrieval
import cairn.authority.sessions as sessions
import cairn.authority.source_time as source_time
import cairn.catalogue.extraction_cache as extraction_cache
import cairn.catalogue.proposal_verification as proposal_verification
import cairn.catalogue.session_verification as session_verification
from cairn.authority.memory_types import MemoryFact
from cairn.catalogue.audit import Scope
from support.pg_statements import (
    ADAPTER_MODULES,
    FORWARDERS,
    NOT_SEAM_CALLS,
    ROOT,
    SEAM_METHODS,
    SEAM_MODULES,
    Sites,
    _functions,
    _modules,
    _own_calls,
    _own_nodes,
    _parameter_names,
    carries_site_sql,
    function_sites,
    site_at,
    site_name,
)
from support.sql_shapes import default_classifier

NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
IDENTITY = UUID("11111111-1111-4111-8111-111111111111")

# A family member: the text and its producer site.
Member = tuple[str, str]


class _Cursor:
    def __init__(self, rows: Sequence[tuple[object, ...]]) -> None:
        self._rows = list(rows)
        self.description: list[tuple[str, ...]] | None = None
        self.rowcount = -1

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._rows)


class _Recorder:
    """A connection, or a fetch, that records each text with the producer
    site of its caller and returns ``rows``."""

    def __init__(self, rows: Sequence[tuple[object, ...]] = ()) -> None:
        self.members: list[Member] = []
        self._rows = rows
        self._classifier = default_classifier()
        self._sites = Sites()

    def _record(self, sql: str) -> None:
        producer = self._classifier.producer(sys._getframe(2))
        if producer is None:
            raise AssertionError(f"no producer site under src/ for {sql[:80]!r}")
        self.members.append((sql, self._sites.resolve(producer)))

    def execute(self, sql: str, parameters: Sequence[object] = (), /) -> _Cursor:
        self._record(sql)
        return _Cursor(self._rows)

    def __call__(
        self, sql: str, parameters: Sequence[object] = ()
    ) -> tuple[tuple[object, ...], ...]:
        self._record(sql)
        return tuple(self._rows)


def _path(module: Any) -> str:
    return Path(module.__file__).resolve().relative_to(ROOT).as_posix()


def _module_tree(module: Any) -> ast.Module:
    return ast.parse(Path(module.__file__).read_text(encoding="utf-8"))


def _literal_arguments(
    module: Any, callee: str, position: int, count: int | None = None
) -> list[tuple[object, ...]]:
    """The constant arguments from ``position`` on (``count`` of them, or
    all) of every call of ``callee`` in ``module`` whose arguments there
    are all constants."""
    found: list[tuple[object, ...]] = []
    for node in ast.walk(_module_tree(module)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == callee
            and len(node.args) > position
        ):
            rest = node.args[position : None if count is None else position + count]
            try:
                found.append(tuple(ast.literal_eval(a) for a in rest))
            except ValueError:
                continue
    return found


def _loop_members(module: Any, start: str, qualname: str | None = None) -> list[Member]:
    """For each ``for name in (<literals>):`` loop in ``module`` (in the
    function ``qualname`` only, when given) whose body holds an f-string
    beginning ``start``, that f-string evaluated with each literal, at the
    site of the call holding it."""
    path = _path(module)
    tree = _module_tree(module)
    scopes: list[ast.AST] = (
        [tree]
        if qualname is None
        else [function for name, function in _functions(tree) if name == qualname]
    )
    assert scopes, f"{path} has no function {qualname}"
    members: list[Member] = []
    for scope in scopes:
        for loop in ast.walk(scope):
            if not (
                isinstance(loop, ast.For)
                and isinstance(loop.target, ast.Name)
                and isinstance(loop.iter, ast.Tuple)
            ):
                continue
            values = [ast.literal_eval(element) for element in loop.iter.elts]
            for node in ast.walk(loop):
                if (
                    isinstance(node, ast.JoinedStr)
                    and isinstance(node.values[0], ast.Constant)
                    and str(node.values[0].value).startswith(start)
                ):
                    site = site_at(path, tree, node.lineno)
                    code = compile(ast.Expression(node), "<site>", "eval")
                    members.extend(
                        (eval(code, {loop.target.id: value}), site)  # noqa: S307
                        for value in values
                    )
    return members


# --- The families ----------------------------------------------------------------


def _extraction_cache() -> list[Member]:
    """``ExtractionCacheStore._read``: the table is one of the cache tables
    (``_CACHE_KIND_BY_TABLE``), with an ``ORDER BY`` suffix for the
    extraction table and a ``fact_id`` filter when the caller passes one.
    The public readers are called with and without a fact."""
    recorder = _Recorder()

    class Store:
        @contextmanager
        def read(self) -> Iterator[_Recorder]:
            yield recorder

    cache = extraction_cache.ExtractionCacheStore.__new__(
        extraction_cache.ExtractionCacheStore
    )
    cache._store = Store()  # type: ignore[assignment]
    cache._logger = None
    cache.get("key")
    cache.get("key", "fact")
    cache.get_embedding("key")
    tables = {text.split()[3] for text, _ in recorder.members}
    assert tables == set(extraction_cache._CACHE_KIND_BY_TABLE)
    return recorder.members


def _proposal_rows() -> list[Member]:
    """``proposal_verification._rows``: every call's table and columns."""
    recorder = _Recorder()
    calls = _literal_arguments(proposal_verification, "_rows", 1)
    for arguments in calls:
        proposal_verification._rows(recorder, *arguments)  # type: ignore[arg-type]
    return recorder.members


def _proposal_outboxes() -> list[Member]:
    """``_History._recorded``: the loop over the outboxes."""
    return _loop_members(proposal_verification, "SELECT 1 FROM ", "_History._recorded")


def _session_rows() -> list[Member]:
    """``session_verification._rows``: every ``_TABLE_ACTIONS`` table and
    every table a call names."""
    recorder = _Recorder()
    tables = set(session_verification._TABLE_ACTIONS)
    tables |= {
        str(arguments[0])
        for arguments in _literal_arguments(session_verification, "_rows", 1)
    }
    for table in sorted(map(str, tables)):
        session_verification._rows(recorder, table)  # type: ignore[arg-type]
    return recorder.members


def _visible_reference() -> list[Member]:
    """``CairnProposals._visible_reference``: the table is the parameter's
    ``Literal``."""
    method = proposals.CairnProposals._visible_reference
    tables = typing.get_args(typing.get_type_hints(method)["table"])
    assert tables
    recorder = _Recorder()
    owner = proposals.CairnProposals.__new__(proposals.CairnProposals)
    for table in tables:
        assert (
            method(owner, recorder, None, IDENTITY, table, None, NOW)  # type: ignore[arg-type]
            is None
        )
    return recorder.members


def _session_turn_tables() -> list[Member]:
    """The loop in ``CairnSessions`` over the two turn outcome tables."""
    return _loop_members(sessions, "SELECT 1 FROM ")


def _flag_context() -> list[Member]:
    """``memory._flag_context``: the two optional ``NOT IN`` clauses, each
    present or absent; the IN lists' lengths fold into one shape."""
    recorder = _Recorder(rows=((1,),))
    fact = MemoryFact(
        fact=SimpleNamespace(fact_id=IDENTITY),  # type: ignore[arg-type]
        source_principal_id=None,
        source_type=None,
        relevance_score=0.0,
    )
    relation = SimpleNamespace(relationship_id=IDENTITY)
    scope = Scope(realm="realm", segments=())
    for links in ([], [relation]):
        for resolutions in ([], [relation]):
            memory._flag_context(
                recorder,
                [fact],
                scope,
                0,
                NOW,
                links,  # type: ignore[arg-type]
                resolutions,  # type: ignore[arg-type]
            )
    return recorder.members


def _source_time() -> list[Member]:
    """``source_time._rows``: every call's prefix, with its IN list."""
    recorder = _Recorder()
    for prefix, *_ in _literal_arguments(source_time, "_rows", 1, 1):
        source_time._rows(recorder, str(prefix), ["x"])
    return recorder.members


def _assertion_attribution() -> list[Member]:
    """The PostgreSQL recall batch; all non-empty IN lengths fold to one shape."""
    recorder = _Recorder()
    memory._load_assertion_rows(recorder, (str(IDENTITY),))
    return recorder.members


def _retrieve_ancestry() -> list[Member]:
    """PostgreSQL Retrieve's ancestry list folds to Recall's existing shape."""
    recorder = _Recorder()
    retrieval._ancestry_fact_ids(recorder, Scope(realm="realm", segments=()))
    return recorder.members


# Each family's enumerator and the number of shapes it yields.
FAMILIES: dict[str, tuple[Callable[[], list[Member]], int]] = {
    "extraction_cache.ExtractionCacheStore._read": (_extraction_cache, 3),
    "proposal_verification._rows": (_proposal_rows, 5),
    "proposal_verification._History._recorded": (_proposal_outboxes, 2),
    "session_verification._rows": (_session_rows, 10),
    "proposals.CairnProposals._visible_reference": (_visible_reference, 2),
    "sessions: the turn outcome loop": (_session_turn_tables, 2),
    "memory._flag_context": (_flag_context, 5),
    "memory._load_assertion_rows": (_assertion_attribution, 1),
    "retrieval._ancestry_fact_ids": (_retrieve_ancestry, 1),
    "source_time._rows": (_source_time, 3),
}


def members() -> list[Member]:
    """Every member of every family, with its producer site."""
    return [
        member
        for enumerate_family, _ in FAMILIES.values()
        for member in enumerate_family()
    ]


# --- The dynamic sites ---------------------------------------------------------

_SLOTS = (
    "interpolates only lists of ? built by joining one ? per value, which "
    "normalise folds into one shape"
)
_CONSTANT = "interpolates only a module constant: one text"
_DIALECT = (
    "interpolates only the connection's octets or octet_length, one text per "
    "dialect; the PostgreSQL text is the entry's text and the SQLite text "
    "its sqlite_text"
)
_LITERAL_CLAUSES = (
    "interpolates only ? lists and clauses the function builds from literals "
    "unconditionally: one shape"
)

# The dynamic sites that are not families, each with why it yields one shape.
EXEMPT: dict[str, str] = {
    "src/cairn/authority/gate.py::grants_for_principal#1": _CONSTANT,
    "src/cairn/authority/gate.py::grants_for_principal_any_realm#1": _CONSTANT,
    "src/cairn/authority/gate.py::grant_by_id#1": _CONSTANT,
    "src/cairn/authority/memory.py::_history_pairs#1": _LITERAL_CLAUSES,
    "src/cairn/authority/memory.py::CairnMemory._links#1": _LITERAL_CLAUSES,
    "src/cairn/authority/memory.py::CairnMemory._links#2": _LITERAL_CLAUSES,
    "src/cairn/authority/memory.py::CairnMemory._candidates#1": _SLOTS,
    "src/cairn/authority/memory.py::_superseded#1": _SLOTS,
    "src/cairn/authority/mutations.py::_load_sources#1": _SLOTS,
    "src/cairn/authority/mutations.py::_revalidate_promotion#1": _SLOTS,
    "src/cairn/authority/mutations.py::_ingesting_principals#1": _SLOTS,
    "src/cairn/authority/mutations.py::_recorded_at#1": _SLOTS,
    "src/cairn/authority/mutations.py::_revalidate_invalidate#1": _SLOTS,
    "src/cairn/authority/mutations.py::_scoped_invalidation_allowed#1": _SLOTS,
    "src/cairn/authority/proposal_codec.py::load_sources#1": _SLOTS,
    "src/cairn/authority/proposals.py::_load#1": _CONSTANT,
    "src/cairn/authority/proposals.py::_load_decision#1": _CONSTANT,
    "src/cairn/authority/proposals.py::CairnProposals.list.<locals>.work#1": _SLOTS,
    "src/cairn/authority/retrieval.py::_index_pending#1": _SLOTS,
    "src/cairn/authority/retrieval.py::_assertion_fact_ids#1": _SLOTS,
    "src/cairn/authority/retrieval.py::_load_candidates#1": _SLOTS,
    "src/cairn/authority/retrieval.py::_load_candidates#2": _SLOTS,
    "src/cairn/catalogue/proposal_verification.py::_History._acceptance#1": _DIALECT,
    "src/cairn/catalogue/verification.py::_verify_assertions#1": _DIALECT,
    "src/cairn/catalogue/verification.py::_verify_evidence_records#1": _DIALECT,
    "src/cairn/catalogue/verification.py::_verify_facts#1": _DIALECT,
    "src/cairn/catalogue/verification.py::_verify_invalidations#1": _DIALECT,
    "src/cairn/projection/repair.py::rows_remain.<locals>.work#1": _SLOTS,
}


# Site calls whose SQL argument the classifier cannot place and that carry
# no SQL, each with the callee's source text when the entry was written and
# what the callee is: a forwarder's or the seam's name that is something
# else. An entry whose
# callee's text changed, or whose site is no longer unclassified, fails the
# families test (``stale_not_sql``); any other unclassified SQL argument
# fails it too.
NOT_SQL: dict[str, tuple[str, str]] = {
    "src/cairn/authority/evidence_read.py::_fetch_checked#1": (
        "attic.fetch",
        "attic.fetch: an Attic's read: a file, or PostgresAttic's own sites",
    ),
    "src/cairn/authority/sessions.py::CairnSessions._mutate.<locals>.mutation#2": (
        "self._write",
        "CairnSessions._write: a method whose own seam calls are sites",
    ),
    "src/cairn/client/cli.py::run#1": (
        "execute",
        "cli.execute: the client's command line",
    ),
    "src/cairn/client/conversation.py::ConversationAdapter._call_untracked#1": (
        "self._write",
        "ConversationAdapter._write: writes a result to the host",
    ),
    "src/cairn/client/turn_receipts.py::ReceiptJournal.begin#1": (
        "_write",
        "turn_receipts._write: writes a receipt file",
    ),
    "src/cairn/client/turn_receipts.py::ReceiptJournal.create#1": (
        "_write",
        "turn_receipts._write: writes a receipt file",
    ),
    "src/cairn/client/turn_receipts.py::ReceiptJournal.finish#1": (
        "_write",
        "turn_receipts._write: writes a receipt file",
    ),
    "src/cairn/client/turn_receipts.py::ReceiptJournal.open#2": (
        "_write",
        "turn_receipts._write: writes a receipt file",
    ),
    "src/cairn/evidence/reconciliation.py::reconcile_evidence#2": (
        "attic.fetch",
        "attic.fetch: an Attic's read: a file, or PostgresAttic's own sites",
    ),
}


def _bindings(function: ast.AST) -> dict[str, list[ast.expr]]:
    found: dict[str, list[ast.expr]] = {}
    for node in _own_nodes(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            found.setdefault(node.target.id, []).append(node.value)
    return found


def _operands(node: ast.expr) -> Iterator[ast.expr]:
    """The operands of a chain of ``+``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        yield from _operands(node.left)
        yield from _operands(node.right)
    else:
        yield node


Classification = str  # "literal", "dynamic", "forwarded" or "unclassified"


def _classify(
    node: ast.expr,
    bindings: dict[str, list[ast.expr]],
    parameters: set[str],
    seen: frozenset[str] = frozenset(),
) -> Classification:
    """What a site call's SQL argument is, by its syntax alone: a literal
    text (a string constant, an f-string without a field, a sum of those, or
    a name bound only to literals), dynamic (an f-string with a field, a sum
    with any other operand, a conditional expression, or a name bound to a
    dynamic value), forwarded (a parameter of the function), or
    unclassified: anything else, a helper's result or an attribute for
    instance, which the families test fails."""
    if isinstance(node, ast.Constant):
        return "literal" if isinstance(node.value, str) else "unclassified"
    if isinstance(node, ast.JoinedStr):
        dynamic = any(isinstance(v, ast.FormattedValue) for v in node.values)
        return "dynamic" if dynamic else "literal"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        leaves = [
            _classify(leaf, bindings, parameters, seen)
            if isinstance(leaf, ast.Constant | ast.JoinedStr)
            else "dynamic"
            for leaf in _operands(node)
        ]
        if "unclassified" in leaves:
            return "unclassified"
        return "dynamic" if "dynamic" in leaves else "literal"
    if isinstance(node, ast.IfExp):
        return "dynamic"
    if isinstance(node, ast.Name):
        if node.id in seen:
            return "unclassified"
        if node.id in bindings:
            found = {
                _classify(value, bindings, parameters, seen | {node.id})
                for value in bindings[node.id]
            }
            for kind in ("unclassified", "forwarded", "dynamic"):
                if kind in found:
                    return kind
            return "literal"
        if node.id in parameters:
            return "forwarded"
    return "unclassified"


def _forwarded_positions() -> dict[str, int]:
    """Each forwarder's short name and the position, among the arguments
    a caller writes, of the parameter it passes on as SQL."""
    found: dict[str, int] = {}
    for relative, tree in _modules():
        path = f"src/{relative}"
        for qualname, definition in _functions(tree):
            if (path, qualname) not in FORWARDERS:
                continue
            positional = [
                a.arg for a in (*definition.args.posonlyargs, *definition.args.args)
            ]
            if positional and positional[0] in ("self", "cls"):
                positional = positional[1:]
            for call in _own_calls(definition):
                target = call.func
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in SEAM_METHODS
                    and call.args
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id in positional
                ):
                    found[qualname.rsplit(".", 1)[-1]] = positional.index(
                        call.args[0].id
                    )
    return found


def _sql_argument(call: ast.Call, positions: dict[str, int]) -> int | None:
    """The position of the SQL argument of a site call that carries SQL: a
    seam method or ``query`` call, a forwarder's call by its name, a call of
    a call's result (``fetch_from(connection)(sql, ...)``), or a bare call
    of a callback, which is a site call only when its first argument is
    syntactically SQL."""
    target = call.func
    name = (
        target.attr
        if isinstance(target, ast.Attribute)
        else target.id
        if isinstance(target, ast.Name)
        else None
    )
    if isinstance(target, ast.Call):
        return 0
    if name in SEAM_METHODS or name == "query":
        return 0
    if name in positions:
        return positions[name]
    # A callback's call: a site call only with an SQL first argument.
    return 0 if isinstance(target, ast.Name) else None


def classified_sites() -> dict[str, Classification]:
    """Every site call above the seam that carries SQL, with its SQL
    argument's classification. A name is looked up in the function's own
    bindings, then the module's; a parameter forwards only in a listed
    forwarder."""
    positions = _forwarded_positions()
    found: dict[str, Classification] = {}
    for relative, tree in _modules():
        if relative in ADAPTER_MODULES or relative in SEAM_MODULES:
            continue
        found.update(classify_module(f"src/{relative}", tree, positions))
    return found


def classify_module(
    path: str, tree: ast.Module, positions: dict[str, int]
) -> dict[str, Classification]:
    """``classified_sites`` for one module."""
    found: dict[str, Classification] = {}
    definitions = dict(_functions(tree))
    module = _bindings_of(tree.body)
    for function in function_sites(tree):
        definition = definitions[function.qualname]
        bindings = {**module, **_bindings(definition)}
        parameters = _parameter_names(definition)
        for ordinal, call in enumerate(function.calls, 1):
            if (path, function.qualname) in NOT_SEAM_CALLS:
                continue
            if not carries_site_sql(call, function):
                continue
            position = _sql_argument(call, positions)
            if position is None:
                continue
            site = site_name(path, function.qualname, ordinal)
            if len(call.args) <= position:
                found[site] = "unclassified"
                continue
            kind = _classify(call.args[position], bindings, parameters)
            if kind == "forwarded" and (path, function.qualname) not in FORWARDERS:
                kind = "unclassified"
            found[site] = kind
    return found


def _bindings_of(statements: list[ast.stmt]) -> dict[str, list[ast.expr]]:
    found: dict[str, list[ast.expr]] = {}
    for node in statements:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            found.setdefault(node.target.id, []).append(node.value)
    return found


def site_callees(path: str, tree: ast.Module) -> dict[str, str]:
    """Each site of a module with its callee's source text."""
    return {
        site_name(path, function.qualname, ordinal): ast.unparse(call.func)
        for function in function_sites(tree)
        for ordinal, call in enumerate(function.calls, 1)
    }


def all_site_callees() -> dict[str, str]:
    found: dict[str, str] = {}
    for relative, tree in _modules():
        found.update(site_callees(f"src/{relative}", tree))
    return found


def stale_not_sql(
    classified: dict[str, Classification],
    callees: dict[str, str],
    listed: dict[str, tuple[str, str]] | None = None,
) -> list[str]:
    """Each listed entry that no longer exempts what it was written for:
    its site is not unclassified, or its callee's text changed."""
    listed = NOT_SQL if listed is None else listed
    stale = []
    for site, (callee, _) in sorted(listed.items()):
        if classified.get(site) != "unclassified":
            stale.append(f"{site}: not an unclassified site")
        elif callees.get(site) != callee:
            stale.append(f"{site}: callee {callee!r} is now {callees.get(site)!r}")
    return stale


def dynamic_sites() -> set[str]:
    """Every site call above the seam whose SQL argument is dynamic."""
    return {site for site, kind in classified_sites().items() if kind == "dynamic"}


def unplaced(classified: dict[str, Classification], covered: set[str]) -> list[str]:
    """The sites the families test fails: dynamic and neither a family's
    nor exempt, or unclassified and not listed as carrying no SQL."""
    return sorted(
        site
        for site, kind in classified.items()
        if (kind == "dynamic" and site not in covered and site not in EXEMPT)
        or (kind == "unclassified" and site not in NOT_SQL)
    )
