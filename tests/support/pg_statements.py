"""The statement registry's tool: generation, policy and its static lists
(plan slice 3, "PR C addendum: the statement registry", with review rounds
1 to 3). Never imported by ``src/``.

Generation is pytest-driven, because the pinned server and its template
exist only inside the test plugin. ``generate-pg LOG_DIR OUTPUT`` consumes
native PostgreSQL shapes from the statement and miss logs and reports
proposed removals before writing.

The generator registers captured statements, every member of every dynamic
family in ``support.pg_families``, and explicit declarations from source.
The check compares the capture and declarations with the packaged registry.

The freshness test regenerates every entry's
resolution and the ``effects`` section from the file's own shapes and
requires equality with the file.

What resolution reads is ``pg_proc.prosqlbody``, the stored body of a
scratch SQL-standard function: an internal text format (``pg_node_tree``).
It is parsed into a tree (``parse_node_tree``), and the policy accounts for
every field of every node kind it admits; an unknown kind, or a field of a
known kind that it does not account for, refuses the shape. The tool runs
only against the pinned server version.

Every statement the resolver sends that holds candidate text goes through
the extended query protocol, which the server refuses for more than one
command (42601), and only after the scanner has read the candidate as one
statement it agrees on with the server (``sql_scan``); the candidate is
planned, by ``EXPLAIN`` of its prepared statement, only after its stored
body has passed the policy and every relation it reads or writes has passed
``relation_guards``, because planning folds constants and reads index
expressions and predicates. The resolver pins ``SESSION_PINS`` for its
transaction and reads them back first.

SQL that reaches a callback through a variable bound outside the function,
an attribute or a call result is not placed as a site. The completeness
plugin still requires its shape to be registered, so the gap is in
attribution, not in what may be sent.

The inventory covers what a statement calls, what its operators' families
and every index of every relation it reads or writes give as support
procedures, and the effects of the definition on each relation. Planner
callbacks of the fixed core (operator selectivity estimators and
``prosupport`` functions) are trusted as part of the engine, not
inventoried.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import TYPE_CHECKING, Any

from cairn.catalogue.pg_migration import EXTENSION_STATE, sound_extension
from cairn.catalogue.pg_statements import FORMAT as REGISTRY_FORMAT
from cairn.catalogue.sql_scan import (
    Shape,
    SqlScanError,
    normalise,
    pieces,
    placeholder_count,
    to_numbered,
)

if TYPE_CHECKING:
    import pytest

    from cairn.catalogue.pg_statements import StatementRegistry

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
REGISTRY_PATH = SRC / "cairn" / "catalogue" / "pg" / "statements.json"
CHECK_OPTION = "--sql-shapes-check-pg"

_SRC_CAIRN = str(SRC / "cairn") + os.sep
_TESTS = str(ROOT / "tests") + os.sep
UNATTRIBUTED = "<unattributed>"


class Classifier:
    """Decides a statement's producer from the stack. Built from the
    tool's lists, so the static tests and this agree."""

    def __init__(
        self,
        forwarders: frozenset[tuple[str, str]],
        adapters: frozenset[str],
    ) -> None:
        self._forwarders = forwarders
        self._adapters = frozenset(str(SRC / path) for path in adapters)
        self._skip = frozenset(str(SRC / path) for path in SEAM_MODULES)
        self._cache: dict[tuple[object, int], str | None] = {}

    def producer(self, frame: FrameType | None) -> str | None:
        """``src/cairn/...py:line`` of the producer, None when the
        statement is a test's own or an adapter's, or ``UNATTRIBUTED``."""
        while frame is not None:
            code = frame.f_code
            filename = code.co_filename
            if filename in self._skip:
                frame = frame.f_back
                continue
            key = (code, frame.f_lineno)
            try:
                return self._cache[key]
            except KeyError:
                pass
            if filename.startswith(_SRC_CAIRN):
                relative = Path(filename).relative_to(ROOT).as_posix()
                if (relative, code.co_qualname) in self._forwarders:
                    frame = frame.f_back
                    continue
                site = (
                    None
                    if filename in self._adapters
                    else f"{relative}:{frame.f_lineno}"
                )
            elif filename.startswith(_TESTS):
                site = None
            else:
                # The standard library, site-packages, generated code:
                # transparent.
                frame = frame.f_back
                continue
            self._cache[key] = site
            return site
        return UNATTRIBUTED


def default_classifier() -> Classifier:
    return Classifier(FORWARDERS, ADAPTER_MODULES)


# --- The static lists -------------------------------------------------------

# The modules allowed to import a database driver, relative to src/. Each
# opens or adapts connections itself; nothing above the seam does.
ADAPTER_MODULES = frozenset(
    {
        "cairn/catalogue/pg_definition.py",
        "cairn/catalogue/pg_lease.py",
        "cairn/catalogue/pg_migration.py",
        "cairn/catalogue/pg_privileges.py",
        "cairn/catalogue/pg_provisioning.py",
        "cairn/catalogue/pg_startup.py",
        "cairn/catalogue/postgres_store.py",
        "cairn/catalogue/postgres_verifier.py",
        "cairn/operations/pg_backup.py",
        "cairn/operations/pg_restore.py",
        "cairn/operations/pg_tools.py",
    }
)
DRIVERS = frozenset({"sqlite3", "psycopg", "psycopg_pool"})
# A seam call inside its own module is not above the seam.
SEAM_MODULES = frozenset({"cairn/catalogue/store.py"})
SEAM_METHODS = frozenset({"execute", "executemany"})

# Functions that pass their own parameter on as the SQL argument of a seam
# call (round 1 answer 5). The producer of a statement is the innermost
# frame above the seam that is not one of these, and a call to one of these
# is a site. File relative to the repository, qualified name as Python
# reports it (``co_qualname``).
FORWARDERS = frozenset(
    {
        ("src/cairn/authority/gate.py", "fetch_from.<locals>.fetch"),
        ("src/cairn/catalogue/transactions.py", "_GuardedTransaction.execute"),
        ("src/cairn/catalogue/transactions.py", "_GuardedTransaction.query"),
    }
)

# Calls the AST pass finds by the method name alone that are not seam
# calls, each with what the receiver is. The site inventory requires every
# other execute and executemany call to be a producer site or a forwarder.
NOT_SEAM_CALLS: dict[tuple[str, str], str] = {
    ("src/cairn/client/claude_lifecycle.py", "_memory"): (
        "cli.execute: the client's command-line entry point, run in process"
    ),
}

# Explicit producer declarations. The generator resolves their shapes
# under the same policy as captured SQL. The inventory proves they ran.
POSTGRES_ONLY_SITES: dict[str, str] = {
    # Recall descriptors.
    "src/cairn/authority/mutations.py::_insert_descriptor#1": (
        "a new fact's descriptors, written in its ingest transaction"
    ),
    "src/cairn/authority/memory.py::_fact_descriptors#1": (
        "a disclosed fact's descriptors and their author, read for history"
    ),
    "src/cairn/catalogue/verification.py::_descriptor_page#1": (
        "the descriptors' first metadata page, keys and lengths only"
    ),
    "src/cairn/catalogue/verification.py::_descriptor_page#2": (
        "a later metadata page of the descriptors, after the last key read"
    ),
    "src/cairn/catalogue/verification.py::_descriptor_range#1": (
        "the descriptor bytes of a range from the first key"
    ),
    "src/cairn/catalogue/verification.py::_descriptor_range#2": (
        "the descriptor bytes of a range between two keys"
    ),
    "src/cairn/catalogue/verification.py::_derived_page#1": (
        "the derived descriptors' first metadata page, keys and lengths only"
    ),
    "src/cairn/catalogue/verification.py::_derived_page#2": (
        "a later metadata page of the derived descriptors, after the last key"
    ),
    "src/cairn/catalogue/verification.py::_verify_derived_descriptors#1": (
        "one derived descriptor's bytes, by key, once its length has passed"
    ),
    # The offline derivation pass (recall v3, stage 5), which runs on a
    # dedicated store. Its INSERT is the one write of
    # fact_derived_descriptors (test_derive_descriptors_registry).
    "src/cairn/operations/derive_descriptors.py::_select#1": (
        "the realm's facts with no author or recipe descriptor, not invalidated"
    ),
    "src/cairn/operations/derive_descriptors.py::_select#2": (
        "the same, for a recipe that takes facts an author described too"
    ),
    "src/cairn/operations/derive_descriptors.py::_body#1": (
        "one selected fact's body, read just before it is sent"
    ),
    "src/cairn/operations/derive_descriptors.py::_write.<locals>.work#1": (
        "whether the fact gained an author descriptor since selection"
    ),
    "src/cairn/operations/derive_descriptors.py::_write.<locals>.work#2": (
        "whether the fact gained a descriptor of the recipe since selection"
    ),
    "src/cairn/operations/derive_descriptors.py::_write.<locals>.work#3": (
        "whether the fact was invalidated since selection"
    ),
    "src/cairn/operations/derive_descriptors.py::_write.<locals>.work#4": (
        "the derived descriptor row, after its audit event"
    ),
    "src/cairn/evidence/pg_attic.py::record_digest#1": (
        "the record a payload must match, read in the caller's transaction"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic.store_in#1": (
        "the stored copy, compared before anything is written"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic.store_in#2": (
        "the payload row, written when none exists"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic.store.<locals>.work#1": (
        "the outbox entries store() admits beside a fixture's payload"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic.fetch#1": (
        "the stored copy, read for the authority"
    ),
    "src/cairn/evidence/delivery.py::_fetch_identities#1": (
        "delivery's batch, identities only, each row re-read in its own transaction"
    ),
    "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#1": (
        "the row re-read in its delivery transaction, its bytes the only ones used"
    ),
    "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#2": (
        "the outbox entries of one evidence identity, counted before the adapter"
    ),
    "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#3": (
        "a refused record or a duplicate, recorded under the full predicate"
    ),
    "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#5": (
        "the confirmation, which deletes the entry only beside its stored copy"
    ),
    "src/cairn/evidence/delivery.py::_record_retry.<locals>.work#1": (
        "the one retry record after a known abort, in a transaction of its own"
    ),
    # The custody verifier's paged reads.
    "src/cairn/catalogue/verification.py::_outbox_page#1": (
        "the evidence outbox's first metadata page, keys and lengths only"
    ),
    "src/cairn/catalogue/verification.py::_outbox_page#2": (
        "a later metadata page of the evidence outbox, after the last key read"
    ),
    "src/cairn/catalogue/verification.py::_outbox_range#1": (
        "the outbox payloads of a range from the first key"
    ),
    "src/cairn/catalogue/verification.py::_outbox_range#2": (
        "the outbox payloads of a range between two keys"
    ),
    "src/cairn/catalogue/verification.py::_attic_page#1": (
        "the Attic's first metadata page, keys and lengths only"
    ),
    "src/cairn/catalogue/verification.py::_attic_page#2": (
        "a later metadata page of the Attic, after the last key read"
    ),
    "src/cairn/catalogue/verification.py::_attic_range#1": (
        "the Attic's payloads and digests of a range from the first key"
    ),
    "src/cairn/catalogue/verification.py::_attic_range#2": (
        "the Attic's payloads and digests of a range between two keys"
    ),
    "src/cairn/catalogue/verification.py::_verify_outbox_unique#1": (
        "check 3, an evidence identity with two outbox entries"
    ),
    "src/cairn/catalogue/verification.py::_verify_copies_agree#1": (
        "check 4, an outbox entry whose bytes differ from the stored copy's"
    ),
    "src/cairn/catalogue/verification.py::_verify_custody_held#1": (
        "check 5, an exact-custody record with neither copy"
    ),
    "src/cairn/catalogue/verification.py::_body_page#1": (
        "a page of fact keys, each with whether its body is valid UTF-8"
    ),
    "src/cairn/catalogue/verification.py::_reason_page#1": (
        "a page of invalidation keys, each with whether its reason is valid UTF-8"
    ),
    "src/cairn/catalogue/verification.py::_bodies_valid#1": (
        "whether each of some bodies is valid UTF-8, once a custody digest differs"
    ),
    "src/cairn/catalogue/verification.py::_reasons_valid#1": (
        "whether each of some reasons is, once a custody digest differs"
    ),
    "src/cairn/catalogue/verification.py::_hash_page#1": (
        "a page of the kept text hashes, after the last key read"
    ),
    # The custody digest's rows, for the writer and the verifier alike.
    "src/cairn/catalogue/custody_binding.py::_assertions#1": (
        "the assertions an event names, each column as its digest covers it"
    ),
    "src/cairn/catalogue/custody_binding.py::_facts#1": (
        "the facts an event names, each body as its SHA-256"
    ),
    "src/cairn/catalogue/custody_binding.py::_invalidations#1": (
        "the invalidations an event names, each reason as its SHA-256"
    ),
    "src/cairn/catalogue/custody_binding.py::_keep_bodies#1": (
        "the SHA-256 of each body a mutation wrote"
    ),
    "src/cairn/catalogue/custody_binding.py::_keep_reasons#1": (
        "the SHA-256 of each reason a mutation wrote"
    ),
    "src/cairn/catalogue/custody_binding.py::kept_text_hashes#1": (
        "the kept hashes of some facts, once a custody digest differs"
    ),
    "src/cairn/catalogue/custody_binding.py::read_results#1": (
        "the stored results a custody checkpoint covers, each as its SHA-256"
    ),
    "src/cairn/catalogue/verification.py::verify_written_checkpoint#1": (
        "the custody checkpoint read back before its commit"
    ),
    # Search repair after custody.
    "src/cairn/evidence/pg_attic.py::PostgresAttic._candidates#1": (
        "R1a, the first page of payloads with no search row"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic._candidates#2": (
        "R1b, a later page of payloads with no search row, after the cursor"
    ),
    "src/cairn/evidence/pg_attic.py::_vector_limited#1": (
        "C, the vector's length computed in a read of its own, for the repair "
        "pass and for the verifier's check of a row with no vector"
    ),
    # The verifier's search check, cairn verify only (slice 5, PR 5.5c).
    "src/cairn/evidence/pg_attic.py::_vector_agrees#1": (
        "E, a stored vector compared on the server with the builder's"
    ),
    "src/cairn/catalogue/verification.py::_search_rows#1": (
        "the search rows of the Attic's first page, keys and NULL-ness only"
    ),
    "src/cairn/catalogue/verification.py::_search_rows#2": (
        "the search rows of a later page of the Attic, keys and NULL-ness only"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic._index.<locals>.work#1": (
        "K, the recheck for a search row under the fence"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic._index.<locals>.work#2": (
        "N, the NULL row of a payload whose vector cannot be represented"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic._index.<locals>.work#3": (
        "P, the vector of the folded text"
    ),
    # The Attic's search.
    "src/cairn/evidence/pg_attic.py::PostgresAttic.search#1": (
        "Q, the evidence identities whose search row matches the folded query"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic.search_after#1": (
        "QP, a page of Q after a payload id and through the bound, for "
        "retrieval's cap after eligibility (PR 5.4b)"
    ),
    "src/cairn/evidence/pg_attic.py::PostgresAttic.search_bound#1": (
        "QB, the highest payload id with a search row, the paged scan's bound"
    ),
    # The semantic index.
    "src/cairn/projection/pg_index.py::PostgresIndex.check_space#1": (
        "M1, whether any indexed fact belongs to a different embedding space"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.check_space#2": (
        "M2, whether any question row belongs to a different embedding space"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._whole#1": (
        "R1, a fact's state row and pooled width, for the reuse check before embedding"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._whole#2": (
        "R2, a fact's chunk count, highest ordinal and width bounds, same snapshot"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._whole#3": (
        "R3, the fact's descriptor, same snapshot, with question vectors on"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._whole#4": (
        "R4, the fact's question rows grouped by source and stamp, with counts, "
        "highest ordinals and width bounds, same snapshot"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._whole#5": (
        "the fact's derived statements, same snapshot, with statement vectors on"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._replace.<locals>.work#1": (
        "W1, a fact's chunks out, under the writer gate"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._replace.<locals>.work#2": (
        "W2, its state row out, in the same transaction"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._replace.<locals>.work#3": (
        "W3, its state row in, the pooled vector one text parameter"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._replace.<locals>.work#4": (
        "W4, each chunk in, one row at a time"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._replace_questions.<locals>.work#1": (
        "W5, a fact's author question rows out, under the writer gate"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._replace_questions.<locals>.work#2": (
        "W6, each question row in, one row at a time"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.clear.<locals>.work#1": (
        "C0, every question row, for rebuild-index"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.clear.<locals>.work#2": (
        "C1, every chunk, after the questions"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.clear.<locals>.work#3": (
        "C2, every state row, after the chunks"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.clear.<locals>.work#4": (
        "C3, every drift reference, in the same transaction"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.clear.<locals>.work#5": (
        "C4, every drift record, in the same transaction"
    ),
    # The embedding drift check's references and record (configured
    # compatible provider): read at a start, written by a start that takes
    # references, and by a mismatch, its confirmation or its clearing.
    "src/cairn/projection/pg_index.py::PostgresIndex._read_drift_store#1": (
        "D1, the space's drift references, at a start"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._read_drift_store#2": (
        "D2, the space's drift rows, in the same snapshot"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._read_drift_store#3": (
        "D3, whether the space has an indexed vector, in the same snapshot"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._read_drift_rows#1": (
        "D2b, the space's drift rows alone, before a check's provider work"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._store_references.<locals>.work#1": (
        "D4, the space's drift references out, under the writer gate"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._store_references.<locals>.work#2": (
        "D5, each drift reference in, one row per side and canary"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._write_drift.<locals>.work#1": (
        "D6, the space's pending drift row out, under the writer gate"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._write_drift.<locals>.work#2": (
        "D7, whether the space's drift is already confirmed"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._write_drift.<locals>.work#3": (
        "D8, the space's pending or confirmed drift row in"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.coverage_audit#1": (
        "A1, a partition's facts beside their state rows and pooled widths, for repair"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.coverage_audit#2": (
        "A2, the partition's chunk counts, highest ordinals and width bounds, same snapshot"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.coverage_audit#3": (
        "A3, the partition's descriptors, same snapshot, with question vectors on"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.coverage_audit#4": (
        "A4, the partition's question rows grouped by fact, source and stamp, "
        "with counts, highest ordinals and width bounds, same snapshot"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.coverage_audit#5": (
        "A5, the partition's derived statements, same snapshot, with statement "
        "vectors on"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex.search#1": (
        "S2, retrieve's plain search over pooled vectors"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._graded#1": (
        "S1, graded recall: each fact's best chunk"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._graded#2": (
        "S3, graded recall: pooled hits and their catalogue bodies"
    ),
    "src/cairn/projection/pg_index.py::PostgresIndex._best_statements#1": (
        "S4, graded recall: the chosen facts' statements, with statement vectors on"
    ),
    "src/cairn/authority/memory.py::_search_keys#1": (
        "the allowed set's author descriptors, by its fact ids alone"
    ),
    "src/cairn/authority/memory.py::_search_keys#2": (
        "the allowed set's derived descriptors of one search-key recipe"
    ),
}


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted((SRC / "cairn").rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        yield relative, ast.parse(path.read_text(encoding="utf-8"), relative)


def _functions(
    tree: ast.AST, prefix: str = ""
) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Every function with its qualified name as ``co_qualname`` gives it."""
    for child in ast.iter_child_nodes(tree):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            name = prefix + child.name
            yield name, child
            yield from _functions(child, name + ".<locals>.")
        elif isinstance(child, ast.ClassDef):
            yield from _functions(child, prefix + child.name + ".")
        else:
            yield from _functions(child, prefix)


def _own_calls(function: ast.AST) -> Iterator[ast.Call]:
    """Calls in ``function``'s own body, not in a nested function."""
    for child in ast.iter_child_nodes(function):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(child, ast.Call):
            yield child
        yield from _own_calls(child)


# --- Call sites -------------------------------------------------------------
#
# A site is a call node, named so that it survives line shifts: the file,
# the qualified name of the function that holds the call (as ``co_qualname``
# gives it, classes and nested functions included), and the call's ordinal,
# from 1, among that function's own site calls in source order. Written
# ``src/cairn/authority/memory.py::CairnMemory.recall#2``. The capture and
# the statement log record the runtime frame's file and line; the tool
# resolves the line to its site through the AST, at generation and at check
# time. A bare call of a callback parameter is a site call only when its
# first argument is syntactically SQL (``sql_first_argument``), though the
# ordinals count every callback call, so that registered sites keep their
# names. Adding a site call before another in the same function changes the
# later one's ordinal, and the registry must then be regenerated.

# The callee names that make a call a site call: the seam's methods, the
# forwarders' own names, and the guarded transaction's query.
SITE_CALL_NAMES = frozenset(
    SEAM_METHODS | {"query"} | {name.rsplit(".", 1)[-1] for _, name in FORWARDERS}
)


class SiteUnresolved(ValueError):
    """A recorded file and line that holds no site call."""


def _parameter_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    arguments = function.args
    return {
        a.arg
        for a in (
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
            *((arguments.vararg,) if arguments.vararg else ()),
            *((arguments.kwarg,) if arguments.kwarg else ()),
        )
    }


# The words SQL text starts with: a string expression whose leading literal
# text starts with one of them, or with a comment, is SQL.
_SQL_STARTS = frozenset(
    {
        "alter", "analyze", "attach", "begin", "commit", "create", "delete",
        "detach", "drop", "end", "explain", "insert", "pragma", "reindex",
        "release", "replace", "rollback", "savepoint", "select", "update",
        "vacuum", "values", "with",
    }
)  # fmt: skip


def _leading_text(node: ast.expr) -> str | None:
    """The literal text a string constant, f-string or ``+`` chain starts
    with, or None for anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        first = node.values[0] if node.values else None
        value = first.value if isinstance(first, ast.Constant) else ""
        return value if isinstance(value, str) else ""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _leading_text(node.left)
    return None


def is_sql_expression(node: ast.expr) -> bool:
    """A string constant, f-string or ``+`` chain whose leading literal text
    starts with an SQL word or a comment."""
    text = _leading_text(node)
    if text is None:
        return False
    text = text.lstrip(" \t\n\r\f\v(")
    word = re.match(r"[A-Za-z]*", text)
    return text.startswith(("--", "/*")) or (
        word is not None and word[0].lower() in _SQL_STARTS
    )


def _single_assignment(function: ast.AST, name: str) -> ast.expr | None:
    """The value of the one binding of ``name`` in ``function``'s own body,
    when it has exactly one and that is a plain assignment."""
    bindings: list[ast.AST] = []
    for node in _own_nodes(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            bindings.append(node)
        elif isinstance(node, ast.alias) and (node.asname or node.name) == name:
            return None
    named = [n for n in bindings if isinstance(n, ast.Name) and n.id == name]
    if len(named) != 1:
        return None
    for node in _own_nodes(function):
        if isinstance(node, ast.Assign) and node.targets == [named[0]]:
            return node.value
        if isinstance(node, ast.AnnAssign) and node.target is named[0]:
            return node.value
    return None


def is_callback_call(call: ast.Call, callbacks: frozenset[str] | set[str]) -> bool:
    """A bare call of a callback the function or an enclosing one received,
    by a name that is not a site call's own."""
    target = call.func
    return (
        isinstance(target, ast.Name)
        and target.id not in SITE_CALL_NAMES
        and target.id in callbacks
    )


def sql_first_argument(call: ast.Call, function: ast.AST) -> bool:
    """Whether a callback call's first argument is syntactically SQL: an SQL
    string expression (``is_sql_expression``), or a local name assigned
    exactly once in ``function`` to one."""
    if not call.args:
        return False
    first = call.args[0]
    if isinstance(first, ast.Name):
        value = _single_assignment(function, first.id)
        return value is not None and is_sql_expression(value)
    return is_sql_expression(first)


def _is_site_call(call: ast.Call, callbacks: set[str]) -> bool:
    """A call the site numbering counts: a seam or forwarder method call, a
    call of a callback the function or an enclosing one received, or a call
    of a call's result (``fetch_from(connection)(sql, ...)``). Numbering
    counts every callback call, so that registered sites keep their
    ordinals; only one whose first argument is syntactically SQL
    (``sql_first_argument``) is a site call for the same-line refusal and
    the classifier (``carries_site_sql``)."""
    target = call.func
    if isinstance(target, ast.Attribute):
        return target.attr in SITE_CALL_NAMES
    if isinstance(target, ast.Name):
        return target.id in SITE_CALL_NAMES or target.id in callbacks
    return isinstance(target, ast.Call)


def carries_site_sql(call: ast.Call, function: FunctionSites) -> bool:
    """Whether a numbered call is a site call: any but a callback call
    whose first argument is not syntactically SQL."""
    return not is_callback_call(call, function.callbacks) or (
        function.definition is not None
        and sql_first_argument(call, function.definition)
    )


def is_opaque_callback_call(call: ast.Call, function: FunctionSites) -> bool:
    """A callback call that takes one or more arguments and is not a site
    call (``carries_site_sql``): it may issue SQL the syntax cannot see.
    A zero-argument call (a clock, ``uuid_factory()``) is not opaque."""
    return (
        is_callback_call(call, function.callbacks)
        and bool(call.args or call.keywords)
        and not carries_site_sql(call, function)
    )


@dataclass(frozen=True, slots=True)
class FunctionSites:
    qualname: str
    line: int
    end_line: int
    calls: tuple[ast.Call, ...]  # site calls, in source order
    callbacks: frozenset[str] = frozenset()  # parameters, its own and enclosing
    definition: ast.AST | None = None


def function_sites(tree: ast.Module) -> list[FunctionSites]:
    """Every function of ``tree`` with its own site calls."""
    found: list[FunctionSites] = []

    def visit(node: ast.AST, prefix: str, callbacks: set[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = prefix + child.name
                own = callbacks | _parameter_names(child)
                calls = sorted(
                    (c for c in _own_calls(child) if _is_site_call(c, own)),
                    key=lambda c: (c.lineno, c.col_offset),
                )
                found.append(
                    FunctionSites(
                        name,
                        child.lineno,
                        child.end_lineno or child.lineno,
                        tuple(calls),
                        frozenset(own),
                        child,
                    )
                )
                visit(child, name + ".<locals>.", own)
            elif isinstance(child, ast.ClassDef):
                visit(child, prefix + child.name + ".", callbacks)
            else:
                visit(child, prefix, callbacks)

    visit(tree, "", set())
    return found


def site_name(path: str, qualname: str, ordinal: int) -> str:
    return f"{path}::{qualname}#{ordinal}"


def reported_line(call: ast.Call) -> int:
    """The line a frame reports while ``call`` is in progress: for a method
    call the line of the method's name, which a receiver spread over
    several lines puts below the call's first line; for any other call its
    first line. A call that unpacks arguments (``*args``, ``**kwargs``) is
    compiled to ``CALL_FUNCTION_EX``, which CPython reports at the whole
    call's first line whatever its shape."""
    unpacks = any(isinstance(argument, ast.Starred) for argument in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    )
    if (
        not unpacks
        and isinstance(call.func, ast.Attribute)
        and call.func.end_lineno is not None
    ):
        return call.func.end_lineno
    return call.lineno


def same_line_site_calls(path: str, tree: ast.Module) -> list[str]:
    """``path:line`` for each line two or more site calls are reported at
    (``reported_line``).
    The capture records a line, not a call, so two such calls would read as
    one site: generation and the static site test refuse them. Counted:
    every site call (``carries_site_sql``), a callback call with an SQL
    first argument included; ``uuid_factory()`` is not. A line with one
    site call and an opaque callback call (``is_opaque_callback_call``) is
    reported too: a statement the opaque call issued would be credited to
    the site call."""
    starts: dict[int, int] = {}
    opaque: set[int] = set()
    for function in function_sites(tree):
        for call in function.calls:
            if carries_site_sql(call, function):
                line = reported_line(call)
                starts[line] = starts.get(line, 0) + 1
            elif is_opaque_callback_call(call, function):
                opaque.add(reported_line(call))
    return [
        f"{path}:{line}"
        for line, count in sorted(starts.items())
        if count > 1 or line in opaque
    ]


def site_at(path: str, tree: ast.Module, line: int) -> str:
    """The site of the call that ``line`` falls in: the innermost function
    holding the line, and the one recognised site call of it holding the
    line. Ordinals stay assigned over every numbered call; the candidates
    are then the calls the same-line check counts (``carries_site_sql``),
    so that ``clock(); reader("SELECT 1")`` is the reader's site. Where
    several hold the line, the one reported at it (``reported_line``) is
    the site. None, or several reported at the line, is a refusal, as is
    an opaque
    callback call (``is_opaque_callback_call``) beside the one."""
    holding = [f for f in function_sites(tree) if f.line <= line <= f.end_line]
    if not holding:
        raise SiteUnresolved(f"{path}:{line}: no function holds the line")
    function = min(holding, key=lambda f: f.end_line - f.line)
    holding_calls = [
        (ordinal, call)
        for ordinal, call in enumerate(function.calls, 1)
        if call.lineno <= line <= (call.end_lineno or call.lineno)
    ]
    calls = [o for o, call in holding_calls if carries_site_sql(call, function)]
    if len(calls) > 1:
        # One call ends where the next begins: ``) or reader(``. The line
        # recorded is the one the call in progress is reported at.
        calls = [
            o
            for o, call in holding_calls
            if reported_line(call) == line and carries_site_sql(call, function)
        ]
    if len(calls) != 1:
        raise SiteUnresolved(
            f"{path}:{line}: {len(calls)} recognised site calls of "
            f"{function.qualname} hold the line"
        )
    if any(is_opaque_callback_call(c, function) for _, c in holding_calls):
        raise SiteUnresolved(
            f"{path}:{line}: an opaque callback call with arguments of "
            f"{function.qualname} shares the line with its site call"
        )
    return site_name(path, function.qualname, calls[0])


def refuse_crowded(path: str, tree: ast.Module) -> None:
    """A module with any line two site calls are reported at attributes no
    line at all, for a recorded statement and a declared one alike."""
    crowded = same_line_site_calls(path, tree)
    if crowded:
        raise SiteUnresolved(
            "ambiguous SQL attribution on one line: " + ", ".join(crowded)
        )


class Sites:
    """Resolves recorded ``path:line`` pairs to sites, parsing each file
    once. Paths are relative to the repository."""

    def __init__(self, root: Path = ROOT) -> None:
        self._root = root
        self._trees: dict[str, ast.Module] = {}

    def resolve(self, recorded: str) -> str:
        path, line = recorded.rsplit(":", 1)
        tree = self._trees.get(path)
        if tree is None:
            source = (self._root / path).read_text(encoding="utf-8")
            tree = ast.parse(source, path)
            refuse_crowded(path, tree)
            self._trees[path] = tree
        return site_at(path, tree, int(line))


@dataclass(frozen=True, slots=True)
class SeamCall:
    path: str  # relative to the repository
    function: str
    line: int
    end_line: int
    method: str
    forwards: bool  # the SQL argument is a bare parameter of the function
    site: str


def seam_calls() -> list[SeamCall]:
    """Every ``execute`` and ``executemany`` call above the seam: under
    ``src/cairn``, outside the seam and adapter modules."""
    found: list[SeamCall] = []
    for relative, tree in _modules():
        if relative in ADAPTER_MODULES or relative in SEAM_MODULES:
            continue
        path = f"src/{relative}"
        ordinals = {
            (function.qualname, id(call)): ordinal
            for function in function_sites(tree)
            for ordinal, call in enumerate(function.calls, 1)
        }
        for name, function in _functions(tree):
            parameters = _parameter_names(function)
            for call in _own_calls(function):
                target = call.func
                if not (
                    isinstance(target, ast.Attribute)
                    and target.attr in SEAM_METHODS
                    and call.args
                ):
                    continue
                first = call.args[0]
                found.append(
                    SeamCall(
                        path,
                        name,
                        call.lineno,
                        call.end_lineno or call.lineno,
                        target.attr,
                        isinstance(first, ast.Name) and first.id in parameters,
                        site_name(path, name, ordinals[(name, id(call))]),
                    )
                )
    return found


def forwarders_found() -> frozenset[tuple[str, str]]:
    return frozenset((c.path, c.function) for c in seam_calls() if c.forwards)


def driver_imports() -> dict[str, set[str]]:
    """Every module under ``src/cairn`` that imports a driver, anywhere in
    its text, and which."""
    found: dict[str, set[str]] = {}
    for relative, tree in _modules():
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            for name in names:
                if name.split(".")[0] in DRIVERS:
                    found.setdefault(relative, set()).add(name.split(".")[0])
    return found


def registry_builders(root: Path = SRC) -> list[tuple[str, str]]:
    """Every place under ``root`` that names ``from_document`` or calls
    ``StatementRegistry`` itself, with its enclosing function."""
    found: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative = path.relative_to(ROOT).as_posix()
        for name, function in [("<module>", tree), *_functions(tree)]:
            for node in _own_nodes(function):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr == "from_document"
                    and isinstance(node.value, ast.Name)
                    and node.value.id in ("StatementRegistry", "cls")
                ) or (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "StatementRegistry"
                ):
                    found.append((relative, name))
    return found


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(function):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        yield child
        yield from _own_nodes(child)


# --- The node tree --------------------------------------------------------


class NodeTreeError(ValueError):
    """The text is not a node tree this parser reads; the shape is refused."""


@dataclass(frozen=True, slots=True)
class Node:
    """``{KIND :field value ...}``. ``fields`` keeps the server's order."""

    kind: str
    fields: tuple[tuple[str, Any], ...]

    def get(self, name: str) -> Any:
        for key, value in self.fields:
            if key == name:
                return value
        raise KeyError(name)

    def names(self) -> tuple[str, ...]:
        return tuple(key for key, _ in self.fields)


@dataclass(frozen=True, slots=True)
class Ids:
    """A typed number list: ``(b ...)`` a bitmapset, ``(o ...)`` OIDs,
    ``(i ...)`` integers, ``(x ...)`` transaction ids."""

    tag: str
    values: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Datum:
    """A constant's value as the server prints it: its length and bytes."""

    length: int
    data: tuple[int, ...]


def _node_tokens(text: str) -> list[str]:
    """``pg_strtok``'s tokens: whitespace separates, each of ``(){}`` is a
    token by itself, and a backslash takes the next character literally."""
    tokens: list[str] = []
    index, length = 0, len(text)
    while index < length:
        character = text[index]
        if character in " \t\n":
            index += 1
            continue
        if character in "(){}":
            tokens.append(character)
            index += 1
            continue
        out: list[str] = []
        while index < length and text[index] not in " \t\n(){}":
            if text[index] == "\\" and index + 1 < length:
                out.append(text[index + 1])
                index += 2
            else:
                out.append(text[index])
                index += 1
        tokens.append("".join(out))
    return tokens


def parse_node_tree(text: str) -> Any:
    """The stored body as Python values: ``Node``, ``list``, ``Ids``,
    ``Datum``, ``None`` for ``<>``, ``bool``, ``int`` and ``str``."""
    tokens = _node_tokens(text)
    value, index = _value(tokens, 0)
    if index != len(tokens):
        raise NodeTreeError("trailing tokens")
    return value


_INTEGER = re.compile(r"-?[0-9]+")


def _value(tokens: list[str], index: int) -> tuple[Any, int]:
    if index >= len(tokens):
        raise NodeTreeError("unexpected end")
    token = tokens[index]
    if token == "{":
        return _node(tokens, index + 1)
    if token == "(":
        return _list(tokens, index + 1)
    if token in (")", "}"):
        raise NodeTreeError("unexpected close")
    if token == "<>":
        return None, index + 1
    if token in ("true", "false"):
        return token == "true", index + 1
    if _INTEGER.fullmatch(token):
        number = int(token)
        if index + 1 < len(tokens) and tokens[index + 1] == "[":
            return _datum(tokens, index + 2, number)
        return number, index + 1
    return token, index + 1


def _datum(tokens: list[str], index: int, length: int) -> tuple[Datum, int]:
    data: list[int] = []
    while index < len(tokens) and tokens[index] != "]":
        if not _INTEGER.fullmatch(tokens[index]):
            raise NodeTreeError("datum byte")
        data.append(int(tokens[index]))
        index += 1
    if index >= len(tokens):
        raise NodeTreeError("unterminated datum")
    return Datum(length, tuple(data)), index + 1


def _node(tokens: list[str], index: int) -> tuple[Node, int]:
    if index >= len(tokens) or not re.fullmatch(r"[A-Z_]+", tokens[index]):
        raise NodeTreeError("node kind")
    kind = tokens[index]
    index += 1
    fields: list[tuple[str, Any]] = []
    while True:
        if index >= len(tokens):
            raise NodeTreeError("unterminated node")
        token = tokens[index]
        if token == "}":
            return Node(kind, tuple(fields)), index + 1
        if not token.startswith(":") or len(token) < 2:
            raise NodeTreeError(f"field name in {kind}")
        value, index = _value(tokens, index + 1)
        fields.append((token[1:], value))


def _list(tokens: list[str], index: int) -> tuple[Any, int]:
    if index < len(tokens) and tokens[index] in ("b", "o", "i", "x"):
        tag = tokens[index]
        index += 1
        numbers: list[int] = []
        while index < len(tokens) and tokens[index] != ")":
            if not _INTEGER.fullmatch(tokens[index]):
                raise NodeTreeError("typed list")
            numbers.append(int(tokens[index]))
            index += 1
        if index >= len(tokens):
            raise NodeTreeError("unterminated list")
        return Ids(tag, tuple(numbers)), index + 1
    items: list[Any] = []
    while True:
        if index >= len(tokens):
            raise NodeTreeError("unterminated list")
        if tokens[index] == ")":
            return items, index + 1
        value, index = _value(tokens, index)
        items.append(value)


# --- The policy -------------------------------------------------------------

# server_version_num of the pinned image (tests/support/postgres.py IMAGE).
PINNED_SERVER_VERSION_NUM = 170012
# The store's own setting (addendum point 9); the tool resolves under it.
# A template, as the store's: pgvector's schema, quoted by the server, fills
# the braces (design note 1, decision 5).
SEARCH_PATH = "pg_catalog, cairn, cairn_index, {}, pg_temp"
CAIRN_SCHEMAS = ("cairn", "cairn_index")
# A SQL function takes at most 100 arguments (FUNC_MAX_ARGS).
MAX_FUNCTION_ARGUMENTS = 100
# The bootstrap superuser's OID, which owns every built-in object.
BOOTSTRAP_SUPERUSER = 10
INTERNAL_LANGUAGE = "internal"

# Types, by pg_type OID, which every PostgreSQL server pins. Double precision
# is a score's type and is bound only in the pooled retrieve statement and
# the embedding drift record's insert (DRIFT_RECORD_SHAPE).
FLOAT8_TYPE = 701
SCALAR_TYPES = {
    25: "text",
    17: "bytea",
    20: "bigint",
    23: "integer",
    16: "boolean",
    FLOAT8_TYPE: "double precision",
}
PARAMETER_TYPES = {
    25: "text",
    17: "bytea",
    20: "bigint",
    FLOAT8_TYPE: "double precision",
}
# The array of each scalar type, admitted only as an IN list's array.
JSON_TYPE = 114
ARRAY_TYPES = {1009: 25, 1001: 17, 1016: 20, 1007: 23, 1000: 16}
# The arrays a catalogue expression may hold: exactly those the pinned
# baseline's expressions use, held to that use by a test.
EXPRESSION_ARRAY_TYPES = {1009: 25}
TEXT_TYPE = 25
C_COLLATION_NAME = "C"
DEFAULT_COLLATION_NAME = "default"

# Text search (slice 5, design note 3, decision 19). tsvector and regconfig
# are in neither SCALAR_TYPES nor PARAMETER_TYPES: each is admitted at
# three positions only, by the walk's search rules (``Walker._search``):
# the value an INSERT's VALUES gives the search table's vector column,
# the argument of length(tsvector), and the constant first argument of
# to_tsvector in those two; and, for the verifier (PR 5.5c), the column
# under IS NULL and the two operands of E below. The relation, the column, the configuration
# and the operator class are resolved by name and namespace at check time.
TSVECTOR_TYPE = 3614
REGCONFIG_TYPE = 3734
INTEGER_TYPE = 23
SEARCH_TABLE = ("cairn_index", "attic_search")
SEARCH_COLUMN = "vector"
SEARCH_CONFIGURATION = ("pg_catalog", "simple")
SEARCH_INDEX_METHOD = "gin"
SEARCH_OPERATOR_CLASS = ("pg_catalog", "tsvector_ops")
TO_TSVECTOR = "pg_catalog.to_tsvector(regconfig,text)"
VECTOR_LENGTH = "pg_catalog.length(tsvector)"
# The Attic's search query (slice 5, design note 4, decision 4): one match,
# ``vector @@ websearch_to_tsquery('simple', ?)``, a top-level conjunct of
# the statement's WHERE (``Walker._match``). tsquery is admitted only as
# that operand's result; no tsquery operator is listed.
TSQUERY_TYPE = 3615
WEBSEARCH_TO_TSQUERY = "pg_catalog.websearch_to_tsquery(regconfig,text)"
VECTOR_MATCH = "pg_catalog.ts_match_vq(tsvector,tsquery)"
# The verifier's search check (slice 5, PR 5.5c): ``vector IS NULL`` on the
# search column (``Walker._nulltest``), and E, ``vector = to_tsvector(...)``
# as the sole target of a one-relation SELECT (``Walker._equal``).
VECTOR_EQUAL = "pg_catalog.tsvector_eq(tsvector,tsvector)"

# pgvector (slice 6, design note 1, decision 8): positions, not a type
# admission. Its routines and its type are members of the extension
# ``vector`` at this version, named without their schema, wherever the DBA
# put it, and recorded as ``vector:<signature>``. A column of the type is
# admitted without typmod, as the argument to cosine_distance or vector_dims;
# the cast from a bare text parameter, through the type's input, as its
# second argument or as an INSERT's VALUES item for a vector column.
# Never an operator: the function spelling only.
VECTOR_EXTENSION = ("vector", "0.8.7")
VECTOR_TYPE_NAME = "vector"
EMBEDDING_TYPMOD = -1
COSINE_DISTANCE = "cosine_distance(vector,vector)"
VECTOR_DIMS = "vector_dims(vector)"
EXTENSION_FUNCTIONS: dict[str, str] = {
    COSINE_DISTANCE: (
        "a chunk's or a fact's score: a vector column against the query, a "
        "text parameter cast to vector"
    ),
    VECTOR_DIMS: "the stored width of a pooled or chunk vector in a coverage read",
}
EXTENSION_SUPPORT: dict[str, str] = {
    "vector_in(cstring,oid,integer)": (
        "the type's input: the cast of a text parameter to vector"
    ),
}

# Permission bits of RTEPERMISSIONINFO.requiredPerms (parsenodes.h AclMode).
ACL_INSERT, ACL_SELECT, ACL_UPDATE, ACL_DELETE = 1, 2, 4, 8
# A column's bit in a bitmapset of columns is its number less this
# (FirstLowInvalidHeapAttributeNumber, -7 in PostgreSQL 17).
COLUMN_BIT_OFFSET = 7
COMMAND_TYPES = {1: "select", 2: "update", 3: "insert", 4: "delete"}


class PolicyRefusal(Exception):
    """A shape the policy refuses. ``rule`` names the rule."""

    def __init__(self, rule: str, detail: str = "") -> None:
        super().__init__(f"{rule}: {detail}" if detail else rule)
        self.rule = rule
        self.detail = detail


def _walked() -> tuple[str]:
    return ("walk",)


def _must(*values: Any) -> tuple[str, frozenset[Any]]:
    return ("value", frozenset(values))


def _reads(what: str) -> tuple[str, str]:
    return ("read", what)


def _ignored(reason: str) -> tuple[str, str]:
    return ("ignore", reason)


_LOCATION = _ignored("a source location; the stored body holds -1")
_INDEX = _ignored("an index into a list the policy reads in full")

# Per admitted node kind, every field: walked (each node in it checked
# under the same policy), required to hold a stated value, read by the
# kind's own check, or ignored with a reason. Any other field, and any
# kind not here, refuses the shape (round 1 answer 1).
NODE_RULES: dict[str, dict[str, tuple[Any, ...]]] = {
    "QUERY": {
        "commandType": _reads("the command: SELECT, INSERT, UPDATE or DELETE"),
        "querySource": _must(0),
        "canSetTag": _ignored("whether the command sets the command tag"),
        "utilityStmt": _must(None),
        "resultRelation": _reads("the written relation"),
        "hasAggs": _ignored("derived; every aggregate is checked where it stands"),
        "hasWindowFuncs": _must(False),
        "hasTargetSRFs": _must(False),
        "hasSubLinks": _ignored("derived; every sub-link is checked where it stands"),
        "hasDistinctOn": _must(False),
        "hasRecursive": _must(False),
        "hasModifyingCTE": _reads("a data-modifying CTE, refused"),
        "hasForUpdate": _reads("a row lock, refused"),
        "hasRowSecurity": _must(False),
        "isReturn": _must(False),
        "cteList": _reads("a CTE, refused"),
        "rtable": _walked(),
        "rteperminfos": _walked(),
        "jointree": _walked(),
        "mergeActionList": _must(None),
        "mergeTargetRelation": _must(0),
        "mergeJoinCondition": _must(None),
        "targetList": _walked(),
        "override": _must(0),
        "onConflict": _walked(),
        "returningList": _walked(),
        "groupClause": _walked(),
        "groupDistinct": _must(False),
        "groupingSets": _must(None),
        "havingQual": _walked(),
        "windowClause": _must(None),
        "distinctClause": _walked(),
        "sortClause": _walked(),
        "limitOffset": _walked(),
        "limitCount": _walked(),
        "limitOption": _must(0),
        "rowMarks": _reads("a row lock, refused"),
        "setOperations": _walked(),
        "constraintDeps": _must(None),
        "withCheckOptions": _must(None),
        "stmt_location": _LOCATION,
        "stmt_len": _ignored("the statement's length in the source"),
    },
    "RANGETBLENTRY": {
        "alias": _walked(),
        "eref": _walked(),
        "rtekind": _reads(
            "a relation, a join or a set operation's arm; every other kind is refused"
        ),
        "relid": _reads(
            "the relation: a plain table in one of the two Cairn schemas; the "
            "definition digest excludes a table outside the manifest"
        ),
        "inh": _ignored("children are refused through the effects section"),
        "relkind": _reads("an ordinary table, or excluded's composite"),
        "rellockmode": _reads("AccessShareLock or RowExclusiveLock, no row lock"),
        "perminfoindex": _INDEX,
        "subquery": _walked(),
        "security_barrier": _must(False),
        "tablesample": _must(None),
        "lateral": _must(False),
        "inFromCl": _ignored("whether the entry was written in FROM"),
        "securityQuals": _must(None),
        "jointype": _reads("an inner or a left join"),
        "joinmergedcols": _ignored(
            "USING columns merged; joinaliasvars, walked, holds them"
        ),
        "joinaliasvars": _walked(),
        "joinleftcols": _ignored("column numbers of the join's inputs"),
        "joinrightcols": _ignored("column numbers of the join's inputs"),
        "join_using_alias": _must(None),
    },
    "ALIAS": {
        "aliasname": _ignored("a name in the statement"),
        "colnames": _ignored("column names"),
    },
    "RTEPERMISSIONINFO": {
        "relid": _reads(
            "the relation: a plain table in one of the two Cairn schemas; the "
            "definition digest excludes a table outside the manifest"
        ),
        "inh": _ignored("children are refused through the effects section"),
        "requiredPerms": _reads("the verbs the statement needs on the relation"),
        "checkAsUser": _must(0),
        "selectedCols": _ignored(
            "the inventory records table-level reads only (``reads``)"
        ),
        "insertedCols": _reads("the columns inserted"),
        "updatedCols": _reads("the columns updated"),
    },
    "FROMEXPR": {"fromlist": _walked(), "quals": _walked()},
    "RANGETBLREF": {"rtindex": _INDEX},
    "JOINEXPR": {
        "jointype": _reads("an inner or a left join"),
        "isNatural": _must(False),
        "larg": _walked(),
        "rarg": _walked(),
        "usingClause": _ignored("the USING column names; quals hold the comparison"),
        "join_using_alias": _must(None),
        "quals": _walked(),
        "alias": _must(None),
        "rtindex": _INDEX,
    },
    "TARGETENTRY": {
        "expr": _walked(),
        "resno": _reads("the column assigned, in a write"),
        "resname": _ignored("the output name"),
        "ressortgroupref": _INDEX,
        "resorigtbl": _ignored("where an output column came from"),
        "resorigcol": _ignored("where an output column came from"),
        "resjunk": _reads("a sort or row-identity entry, not an assignment"),
    },
    "VAR": {
        "varno": _reads("the range-table entry the column belongs to"),
        "varattno": _reads("the column; a system column is refused"),
        "vartype": _reads("the column's type"),
        "vartypmod": _reads("-1, including for columns of pgvector's type"),
        "varcollid": _reads("the column's collation"),
        "varnullingrels": _ignored("outer-join nullability, planner information"),
        "varlevelsup": _reads("the query level the column belongs to"),
        "varnosyn": _ignored("the entry as written, the same column"),
        "varattnosyn": _ignored("the column as written, the same column"),
        "location": _LOCATION,
    },
    "PARAM": {
        "paramkind": _must(0),
        "paramid": _reads("the parameter's position"),
        "paramtype": _reads("the parameter's type"),
        "paramtypmod": _must(-1),
        "paramcollid": _ignored("an operator's input collation is what is checked"),
        "location": _LOCATION,
    },
    "CONST": {
        "consttype": _reads("the constant's type"),
        "consttypmod": _must(-1),
        "constcollid": _ignored("an operator's input collation is what is checked"),
        "constlen": _ignored("the type's storage length"),
        "constbyval": _ignored("the type's storage form"),
        "constisnull": _ignored("whether the constant is NULL"),
        "location": _LOCATION,
        "constvalue": _ignored("the value its type's input routine produced"),
    },
    "OPEXPR": {
        "opno": _reads("the operator, dispatched through its families"),
        "opfuncid": _reads("the operator's function, which must be its oprcode"),
        "opresulttype": _reads("the result type"),
        "opretset": _must(False),
        "opcollid": _ignored("the result's collation"),
        "inputcollid": _reads("the input collation"),
        "args": _walked(),
        "location": _LOCATION,
    },
    "SCALARARRAYOPEXPR": {
        "opno": _reads("the operator, dispatched through its families"),
        "opfuncid": _reads("the operator's function, which must be its oprcode"),
        "hashfuncid": _must(0),
        "negfuncid": _must(0),
        "useOr": _ignored("ANY or ALL; both are covered by the operator's support"),
        "inputcollid": _reads("the input collation"),
        "args": _walked(),
        "location": _LOCATION,
    },
    "ARRAYEXPR": {
        "array_typeid": _reads("an array of an admitted type"),
        "array_collid": _ignored("the comparison's input collation decides"),
        "element_typeid": _reads("an admitted type"),
        "elements": _walked(),
        "multidims": _must(False),
        "location": _LOCATION,
    },
    "BOOLEXPR": {
        "boolop": _must("and", "or", "not"),
        "args": _walked(),
        "location": _LOCATION,
    },
    "FUNCEXPR": {
        "funcid": _reads("the function called"),
        "funcresulttype": _reads("the result type"),
        "funcretset": _must(False),
        "funcvariadic": _must(False),
        "funcformat": _ignored("how the call was written; the function decides"),
        "funccollid": _ignored("the result's collation"),
        "inputcollid": _reads("the input collation"),
        "args": _walked(),
        "location": _LOCATION,
    },
    "AGGREF": {
        "aggfnoid": _reads("the aggregate, with its pg_aggregate functions"),
        "aggtype": _reads("the result type"),
        "aggcollid": _ignored("the result's collation"),
        "inputcollid": _reads("the input collation"),
        "aggtranstype": _must(0),
        "aggargtypes": _reads("the argument types"),
        "aggdirectargs": _must(None),
        "args": _walked(),
        "aggorder": _must(None),
        "aggdistinct": _must(None),
        "aggfilter": _must(None),
        "aggstar": _ignored("count(*) against count(x); the aggregate decides"),
        "aggvariadic": _must(False),
        "aggkind": _must("n"),
        "aggpresorted": _must(False),
        "agglevelsup": _must(0),
        "aggsplit": _must(0),
        "aggno": _must(-1),
        "aggtransno": _must(-1),
        "location": _LOCATION,
    },
    "SUBLINK": {
        "subLinkType": _reads("EXISTS, ANY or a scalar sub-select"),
        "subLinkId": _must(0),
        "testexpr": _walked(),
        "operName": _ignored("the operator's name; testexpr holds the operator"),
        "subselect": _walked(),
        "location": _LOCATION,
    },
    "SORTGROUPCLAUSE": {
        "tleSortGroupRef": _reads("the key's target entry"),
        "eqop": _reads("the equality operator, dispatched through its families"),
        "sortop": _reads("the ordering operator, dispatched through its families"),
        "nulls_first": _ignored("where NULL sorts"),
        "hashable": _ignored("whether the key can be hashed; eqop's families decide"),
    },
    "COALESCEEXPR": {
        "coalescetype": _reads("the result type"),
        "coalescecollid": _ignored("the result's collation"),
        "args": _walked(),
        "location": _LOCATION,
    },
    # A set operation (Operator, 27 November 2026): UNION only, of two arms,
    # each a sub-select entry of the query's range table whose query is
    # walked there under the whole policy. Read by Walker._set_operation.
    "SETOPERATIONSTMT": {
        "op": _reads("the operation: UNION only; INTERSECT and EXCEPT are refused"),
        "all": _reads(
            "UNION ALL, which has no group clauses, or UNION, which has one per column"
        ),
        "larg": _reads(
            "the left arm: a reference to a sub-select entry, never a nested set operation"
        ),
        "rarg": _reads(
            "the right arm: a reference to a sub-select entry, never a nested set operation"
        ),
        "colTypes": _reads("each result column's type, one of the five admitted"),
        "colTypmods": _reads("each result column's type modifier, which must be -1"),
        "colCollations": _reads(
            "each result column's collation: C for text, none otherwise"
        ),
        "groupClauses": _walked(),
    },
    "NULLTEST": {
        "arg": _walked(),
        "nulltesttype": _must(0, 1),
        "argisrow": _must(False),
        "location": _LOCATION,
    },
    # CASE is used in CHECK constraints and in guarded distance reads.
    "CASEEXPR": {
        "casetype": _reads("the result type"),
        "casecollid": _ignored("the result's collation"),
        "arg": _must(None),
        "args": _walked(),
        "defresult": _walked(),
        "location": _LOCATION,
    },
    "CASEWHEN": {"expr": _walked(), "result": _walked(), "location": _LOCATION},
    # A cast through text: in a catalogue expression to json, whose input
    # routine is pg_catalog's json_in, the argument's type checked where it
    # stands; in a statement to pgvector's type alone, from a bare text
    # parameter at a vector position (``Walker._coerceviaio``).
    "COERCEVIAIO": {
        "arg": _walked(),
        "resulttype": _reads("json in a catalogue expression, vector in a statement"),
        "resultcollid": _must(0),
        "coerceformat": _ignored("how the cast was written"),
        "location": _LOCATION,
    },
    "JSONISPREDICATE": {
        "expr": _walked(),
        "format": _must(None),
        "item_type": _ignored(
            "which JSON kind is tested; the built-in parser tests it"
        ),
        "unique_keys": _ignored("whether keys must be unique; the parser checks it"),
        "location": _LOCATION,
    },
}
# IS DISTINCT FROM: an operator call, read as OPEXPR is.
NODE_RULES["DISTINCTEXPR"] = NODE_RULES["OPEXPR"]
NODE_RULES["NULLIFEXPR"] = NODE_RULES["OPEXPR"]

# The kinds each walked context admits, all with their fields from
# ``NODE_RULES``. A catalogue expression context admits exactly the kinds
# the pinned baseline uses there, and a test holds each set to that use:
# 166 CHECK constraints, one index expression, no index predicate, no
# generated column or default, and four trigger WHEN clauses.
EXPRESSION_ONLY_KINDS = frozenset({"DISTINCTEXPR", "JSONISPREDICATE"})
CONTEXT_KINDS: dict[str, frozenset[str]] = {
    "statement": frozenset(NODE_RULES) - EXPRESSION_ONLY_KINDS,
    "check": frozenset(
        {
            "ARRAYEXPR",
            "BOOLEXPR",
            "CASEEXPR",
            "CASEWHEN",
            "COERCEVIAIO",
            "CONST",
            "FUNCEXPR",
            "JSONISPREDICATE",
            "NULLTEST",
            "OPEXPR",
            "SCALARARRAYOPEXPR",
            "VAR",
        }
    ),
    "index": frozenset({"CONST", "FUNCEXPR", "VAR"}),
    "predicate": frozenset(),
    "generated": frozenset(),
    "when": frozenset({"BOOLEXPR", "DISTINCTEXPR", "NULLTEST", "VAR"}),
}
EXPRESSION_CONTEXTS = tuple(c for c in CONTEXT_KINDS if c != "statement")
# The range-table entries a catalogue expression's column may name: the
# table, and in a trigger's WHEN clause OLD (1) and NEW (2).
_EXPRESSION_VARNOS = {"when": frozenset({1, 2})}
# The fields of an admitted kind that hold a type, read in an expression
# context as one of SCALAR_TYPES, pinned built-in base types (no domain).
_EXPRESSION_TYPE_FIELDS = frozenset(
    {"vartype", "consttype", "opresulttype", "funcresulttype", "casetype"}
)

# SubLinkType (primnodes.h): EXISTS_SUBLINK, ANY_SUBLINK and EXPR_SUBLINK.
SUBLINK_TYPES = frozenset({0, 2, 4})
# Range-table entry kinds (parsenodes.h RTEKind): RTE_RELATION, RTE_JOIN.
RTE_RELATION, RTE_SUBQUERY, RTE_JOIN, RTE_FUNCTION = 0, 1, 2, 3
# SetOperation (parsenodes.h): SETOP_UNION; INTERSECT is 2 and EXCEPT 3.
SETOP_UNION = 1
# JoinType: JOIN_INNER and JOIN_LEFT.
JOIN_TYPES = frozenset({0, 1})
# AccessShareLock for a read, RowExclusiveLock for a written relation.
LOCK_MODES = frozenset({1, 3})

# Functions a statement names, directly or through an operator, each with
# its reason (round 1 answer 1). Each must be in pg_catalog, internal,
# owned by the bootstrap superuser, not SECURITY DEFINER, immutable or
# stable, and neither set-returning nor variadic.
CALLED_FUNCTIONS: dict[str, str] = {
    "pg_catalog.byteaeq(bytea,bytea)": (
        "bytea = bytea: comparing caller bytes and octets"
    ),
    "pg_catalog.count()": ("count(*)"),
    "pg_catalog.encode(bytea,text)": (
        "a body or reason in hexadecimal, for the verifier's UTF-8 check"
    ),
    "pg_catalog.int4eq(integer,integer)": (
        "integer = integer: a constant comparison such as the empty-list 1 = 1"
    ),
    "pg_catalog.int8(integer)": (
        "integer to bigint: a literal or the width of a guarded distance operand"
    ),
    "pg_catalog.int84ge(bigint,integer)": ("bigint >= integer literal"),
    "pg_catalog.int84pl(bigint,integer)": ("bigint + integer literal: attempts + 1"),
    "pg_catalog.int8eq(bigint,bigint)": ("bigint = bigint"),
    "pg_catalog.int8gt(bigint,bigint)": ("bigint > bigint"),
    "pg_catalog.int8le(bigint,bigint)": ("bigint <= bigint"),
    "pg_catalog.length(bytea)": ("length of a bytea value in bytes"),
    "pg_catalog.float8(integer)": (
        "the implicit cast of an integer literal to double precision: a "
        "score's 2 - cosine_distance(...) and its / 2"
    ),
    "pg_catalog.float8div(double precision,double precision)": (
        "double precision / double precision: a score's / 2"
    ),
    "pg_catalog.float8gt(double precision,double precision)": (
        "double precision > double precision: a score above the cut"
    ),
    "pg_catalog.float8le(double precision,double precision)": (
        "double precision <= double precision: pooled retrieve drops NaN"
    ),
    "pg_catalog.float8eq(double precision,double precision)": (
        "NULLIF turns an all-NaN minimum chunk distance into NULL"
    ),
    "pg_catalog.float8mi(double precision,double precision)": (
        "double precision - double precision: a score's 2 - cosine_distance(...)"
    ),
    "pg_catalog.max(bigint)": ("max over a bigint column: a fact's last ordinal"),
    "pg_catalog.max(integer)": "greatest stored chunk width",
    "pg_catalog.md5(text)": (
        "a fact's scope as its md5 tag, a fixed-length text in place of "
        "the scope itself"
    ),
    VECTOR_LENGTH: (
        "the lexeme count of the vector the repair batch's compute-only "
        "statement C constructs (design note 5, decision 4); its one argument "
        "is the exact to_tsvector call"
    ),
    "pg_catalog.min(text)": ("min over a text column"),
    "pg_catalog.min(double precision)": (
        "least guarded distance over a fact's chunks or statements"
    ),
    "pg_catalog.min(integer)": "least stored chunk width",
    "pg_catalog.octet_length(bytea)": (
        "StoreConnection.octet_length on a bytea column"
    ),
    "pg_catalog.octet_length(text)": ("StoreConnection.octet_length on a text column"),
    "pg_catalog.sha256(bytea)": (
        "the digest of a body or reason, for the custody digest: the text "
        "itself stays on the server"
    ),
    "pg_catalog.sum(integer)": (
        "sum over an integer expression, such as length(bytea)"
    ),
    "pg_catalog.text_gt(text,text)": ("text > text, under collation C"),
    "pg_catalog.text_le(text,text)": ("text <= text, under collation C"),
    "pg_catalog.texteq(text,text)": ("text = text, and an IN list over text"),
    "pg_catalog.textne(text,text)": ("text <> text, and NOT IN over text"),
    "pg_catalog.textregexeq(text,text)": (
        "text ~ text: the verifier's UTF-8 check, its pattern one parameter"
    ),
    TO_TSVECTOR: (
        "the search vector of a payload's folded text under pg_catalog.simple, "
        "a constant configuration and one bare text parameter (decision 19)"
    ),
    VECTOR_MATCH: (
        "tsvector @@ tsquery: the search column matched against the Attic's "
        "query, a top-level conjunct of WHERE (design note 4, decision 4)"
    ),
    VECTOR_EQUAL: (
        "tsvector = tsvector: the search column against the builder's vector, "
        "the verifier's comparison E and its sole target (PR 5.5c)"
    ),
    WEBSEARCH_TO_TSQUERY: (
        "the Attic's folded query under pg_catalog.simple, a constant "
        "configuration and one bare text parameter, as the match's right "
        "operand only (design note 4, decision 4)"
    ),
}

# The closed class of application helpers (round 2 answer 3): SQL
# functions of the baseline, pinned by its hash and the digest.
APPLICATION_HELPERS: dict[str, str] = {
    "cairn.octets(text)": "StoreConnection.octets on a text column: its UTF-8 octets",
    "cairn.octets(bytea)": "StoreConnection.octets on a bytea column: the value itself",
}

# Routines the executor reaches by dispatch, each with the construct that
# reaches it (round 1 answer 1, round 2 answer 1). The same properties as
# a called function, except volatility, which a support routine's caller
# fixes.
SUPPORT_ROUTINES: dict[str, str] = {
    "pg_catalog.btequalimage(oid)": (
        "B-tree equalimage of integer_ops and bytea_ops: deduplication support of an operator's family or an index's class"
    ),
    "pg_catalog.btint4cmp(integer,integer)": (
        "B-tree ordering of integer_ops, for integer operators"
    ),
    "pg_catalog.btint4sortsupport(internal)": ("B-tree sort support of integer_ops"),
    "pg_catalog.btint84cmp(bigint,integer)": (
        "B-tree cross-type ordering of integer_ops, for bigint against an integer literal"
    ),
    "pg_catalog.btint8cmp(bigint,bigint)": (
        "B-tree ordering of integer_ops, for bigint operators, sort keys and indexes"
    ),
    "pg_catalog.btint8sortsupport(internal)": (
        "B-tree sort support of integer_ops for bigint"
    ),
    "pg_catalog.bttext_pattern_cmp(text,text)": (
        "B-tree ordering of text_pattern_ops, a family the text equality operator belongs to"
    ),
    "pg_catalog.bttext_pattern_sortsupport(internal)": (
        "B-tree sort support of text_pattern_ops"
    ),
    "pg_catalog.bttextcmp(text,text)": (
        "B-tree ordering of text_ops: text operators, sort keys and indexes"
    ),
    "pg_catalog.bttextsortsupport(internal)": (
        "B-tree sort support of text_ops: a real Sort over a text key"
    ),
    "pg_catalog.btvarstrequalimage(oid)": ("B-tree equalimage of text_ops"),
    "pg_catalog.bytea_sortsupport(internal)": ("B-tree sort support of bytea_ops"),
    "pg_catalog.byteacmp(bytea,bytea)": (
        "B-tree ordering of bytea_ops: bytea comparisons and indexes"
    ),
    "pg_catalog.byteain(cstring)": ("input routine of bytea, for a bytea constant"),
    "pg_catalog.btfloat8cmp(double precision,double precision)": (
        "B-tree ordering of float_ops, for double precision operators"
    ),
    "pg_catalog.btfloat8sortsupport(internal)": ("B-tree sort support of float_ops"),
    "pg_catalog.float8lt(double precision,double precision)": (
        "the function of min(double precision)'s sort operator"
    ),
    "pg_catalog.float8in(cstring)": (
        "input routine of double precision, for a score's constant bound"
    ),
    "pg_catalog.float8smaller(double precision,double precision)": (
        "transition and combine function of min(double precision)"
    ),
    "pg_catalog.in_range(double precision,double precision,double precision,boolean,boolean)": (
        "B-tree in_range of float_ops for double precision, declared by the family"
    ),
    "pg_catalog.int8larger(bigint,bigint)": (
        "transition and combine function of max(bigint)"
    ),
    "pg_catalog.int4larger(integer,integer)": "transition and combine for max(integer)",
    "pg_catalog.int4smaller(integer,integer)": "transition and combine for min(integer)",
    "pg_catalog.int4gt(integer,integer)": "sort operator of max(integer)",
    "pg_catalog.int4lt(integer,integer)": "sort operator of min(integer)",
    # The six support procedures of GIN's tsvector_ops, which the search
    # table's index declares at tsvector (amprocnum 1 to 6): catalogue
    # dependencies the resolver records for every statement that reads or
    # writes the table, drafted with Policy.discover and each fixed here
    # with its use.
    "pg_catalog.gin_cmp_prefix(text,text,smallint,internal)": (
        "GIN comparePartial of tsvector_ops: a prefix match in an index scan"
    ),
    "pg_catalog.gin_cmp_tslexeme(text,text)": (
        "GIN compare of tsvector_ops: orders the lexemes in the index on every "
        "vector inserted"
    ),
    "pg_catalog.gin_extract_tsquery(tsvector,internal,smallint,internal,internal,internal,internal)": (
        "GIN extractQuery of tsvector_ops: a query's keys in an index scan"
    ),
    "pg_catalog.gin_extract_tsvector(tsvector,internal,internal)": (
        "GIN extractValue of tsvector_ops: the lexemes of each vector inserted"
    ),
    "pg_catalog.gin_tsquery_consistent(internal,smallint,tsvector,integer,internal,internal,internal,internal)": (
        "GIN consistent of tsvector_ops: whether an indexed row matches a query"
    ),
    "pg_catalog.gin_tsquery_triconsistent(internal,smallint,tsvector,integer,internal,internal,internal)": (
        "GIN triConsistent of tsvector_ops: the ternary form of consistent"
    ),
    "pg_catalog.hashint4(integer)": ("hash of integer_ops, for integer equality"),
    "pg_catalog.hashint4extended(integer,bigint)": ("extended hash of integer_ops"),
    "pg_catalog.hashint8(bigint)": (
        "hash of integer_ops for bigint: equality, hashed grouping and IN lists"
    ),
    "pg_catalog.hashint8extended(bigint,bigint)": (
        "extended hash of integer_ops for bigint"
    ),
    "pg_catalog.hashtext(text)": ("hash of text_ops: text equality, a hashed IN list"),
    "pg_catalog.hashtextextended(text,bigint)": ("extended hash of text_ops"),
    "pg_catalog.hashvarlena(internal)": ("hash of bytea_ops, for bytea equality"),
    "pg_catalog.hashvarlenaextended(internal,bigint)": ("extended hash of bytea_ops"),
    "pg_catalog.in_range(bigint,bigint,bigint,boolean,boolean)": (
        "B-tree in_range of integer_ops for bigint, declared by the family"
    ),
    "pg_catalog.in_range(integer,integer,integer,boolean,boolean)": (
        "B-tree in_range of integer_ops for integer, declared by the family"
    ),
    "pg_catalog.int4_sum(bigint,integer)": ("transition function of sum(integer)"),
    "pg_catalog.int4in(cstring)": ("input routine of integer, for an integer literal"),
    "pg_catalog.int8eq(bigint,bigint)": (
        "the equality function of a bigint group or distinct key"
    ),
    "pg_catalog.int8gt(bigint,bigint)": (
        "the function of a bigint descending sort operator"
    ),
    "pg_catalog.int8inc(bigint)": ("transition function of count(*)"),
    "pg_catalog.int8lt(bigint,bigint)": ("the function of a bigint sort operator"),
    "pg_catalog.int8pl(bigint,bigint)": ("combine function of count(*)"),
    "pg_catalog.regconfigin(cstring)": (
        "input routine of regconfig, for to_tsvector's constant configuration"
    ),
    "pg_catalog.text_lt(text,text)": ("the function of a text sort operator"),
    "pg_catalog.text_smaller(text,text)": (
        "transition and combine function of min(text)"
    ),
    "pg_catalog.texteq(text,text)": (
        "the equality function of a text group or distinct key, and NOT IN's negator"
    ),
    "pg_catalog.textin(cstring)": ("input routine of text, for a text literal"),
    "pg_catalog.textne(text,text)": ("the negator of text equality, for a NOT IN list"),
    "pg_catalog.tsvector_cmp(tsvector,tsvector)": (
        "B-tree ordering of tsvector_ops, the family of the verifier's "
        "comparison E (PR 5.5c)"
    ),
}

# Shapes allowed an operator or sort over text whose input collation is
# not C, each with its reason.
COLLATION_EXCEPTIONS: dict[str, str] = {
    json.dumps(list(segments), ensure_ascii=False): (
        "encode()'s result has the database's collation; it is hexadecimal "
        "digits, and the pattern's ranges are of ASCII digits and letters, "
        "which the server compares by code point under any collation"
    )
    for segments in (
        (
            "SELECT fact_id, encode(body, 'hex') ~ ? FROM facts "
            "WHERE fact_id > ? ORDER BY fact_id LIMIT ?",
        ),
        (
            "SELECT fact_id, encode(reason, 'hex') ~ ? FROM fact_invalidations "
            "WHERE fact_id > ? ORDER BY fact_id LIMIT ?",
        ),
        (
            "SELECT fact_id, encode(body, 'hex') ~ ? FROM facts WHERE fact_id IN ",
            "",
        ),
        (
            "SELECT fact_id, encode(reason, 'hex') ~ ? FROM fact_invalidations "
            "WHERE fact_id IN ",
            "",
        ),
        (
            "SELECT cairn.octets(p.body)=cairn.octets(s.body), "
            "encode(p.body, 'hex') ~ ?, encode(s.body, 'hex') ~ ? "
            "FROM facts p, facts s WHERE p.fact_id=? AND s.fact_id=?",
        ),
    )
}
# Shapes allowed an expression in an assigned position, each with its
# reason (round 1 answer 4). The four below assign an integer literal to a
# bigint column: the parser types the literal integer and wraps it in the
# implicit cast int8(integer), so the target is a function call over a
# constant, with no parameter beneath it.
_INTEGER_LITERAL = (
    "an integer literal into a bigint column: the implicit cast "
    "int8(integer) over a constant, no parameter beneath"
)
ASSIGNMENT_EXCEPTIONS: dict[str, str] = {
    json.dumps([text], ensure_ascii=False): _INTEGER_LITERAL
    for text in (
        "INSERT INTO audit_heads (chain_kind, chain_identity, last_sequence, "
        "last_hash) VALUES ('realm', ?, 0, ?)",
        "INSERT INTO audit_scope_index (chain_kind, chain_identity, sequence, "
        "role, ordinal, segment_kind, segment_id) VALUES (?, ?, ?, ?, -1, NULL, NULL)",
        "INSERT INTO evidence_outbox (work_id, kind, evidence_id, mutation_id, "
        "payload, created_at, attempts) VALUES (?, 'store-payload', ?, ?, ?, ?, 0)",
        "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
        "created_at, attempts) VALUES (?, ?, ?, ?, ?, 0)",
        "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
        "created_at, attempts) VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
    )
}
_INCREMENT = (
    "attempts = attempts + 1: the row's own bigint column plus an integer "
    "literal, no parameter beneath"
)
ASSIGNMENT_EXCEPTIONS.update(
    {
        json.dumps([text], ensure_ascii=False): _INCREMENT
        for text in (
            "UPDATE projection_outbox SET attempts = attempts + 1, "
            "last_attempt_at = ?, last_failure_code = ? "
            "WHERE work_id = ? AND attempts = ? RETURNING work_id",
            "UPDATE evidence_outbox SET attempts = attempts + 1, "
            "last_attempt_at = ?, last_failure_code = ? WHERE work_id = ? "
            "AND evidence_id = ? AND attempts = ? RETURNING work_id",
        )
    }
)
ASSIGNMENT_EXCEPTIONS.update(
    {
        json.dumps(
            [
                "INSERT INTO text_hashes (fact_id, text, sha256) "
                f"SELECT {row}.fact_id, '{text}'::text, sha256({row}.{text}) "
                f"FROM {table} AS {row} WHERE {row}.fact_id IN ",
                " AND NOT EXISTS (SELECT 1 FROM text_hashes AS k "
                f"WHERE k.fact_id = {row}.fact_id AND k.text = '{text}')",
            ]
        ): (
            "INSERT ... SELECT: the SHA-256 the server takes of texts the same "
            "transaction wrote, in one statement for a whole batch; its "
            "parameters are only the identities in the WHERE clause"
        )
        for table, row, text in (
            ("facts", "f", "body"),
            ("fact_invalidations", "i", "reason"),
        )
    }
)


# The repair batch's three statements (design note 5, decision 4), as
# candidates: PR 5.3b1 proves the rules that admit them by resolving them in
# fixtures under the same policy, and PR 5.5r registers them at their
# caller, the repair batch, which indexes a payload after custody commits.
# C computes a vector and reads no table, P persists one, N persists a NULL
# vector.
SEARCH_CANDIDATES = {
    "P": (
        "INSERT INTO attic_search (payload_id, vector) "
        "VALUES (?, to_tsvector('simple', ?))"
    ),
    "C": "SELECT length(to_tsvector('simple', ?))",
    "N": "INSERT INTO attic_search (payload_id) VALUES (?)",
    # The Attic's search (design note 4, decision 1), registered at its
    # caller, PostgresAttic.search.
    "Q": (
        "SELECT p.evidence_id FROM attic_search s, attic_payloads p "
        "WHERE p.id = s.payload_id "
        "AND s.vector @@ websearch_to_tsquery('simple', ?) "
        "ORDER BY p.id LIMIT ?"
    ),
    # Its pages, after a payload id and through a bound, each identity with
    # its payload id (PR 5.4b), registered at its caller,
    # PostgresAttic.search_after: Q with two more top-level conjuncts,
    # which _match admits as it is.
    "QP": (
        "SELECT p.id, p.evidence_id FROM attic_search s, attic_payloads p "
        "WHERE p.id = s.payload_id "
        "AND s.vector @@ websearch_to_tsquery('simple', ?) "
        "AND p.id > ? AND p.id <= ? ORDER BY p.id LIMIT ?"
    ),
    # The bound, read once before the first page (PR 5.4b): the highest
    # payload id with a search row, PostgresAttic.search_bound.
    "QB": "SELECT payload_id FROM attic_search ORDER BY payload_id DESC LIMIT 1",
    # The verifier's search check (PR 5.5c): a page's search rows with
    # whether each holds a vector, and E, a stored vector against the
    # builder's, registered at verification._search_rows and
    # pg_attic._vector_agrees.
    "S": (
        "SELECT payload_id, vector IS NULL FROM attic_search "
        "WHERE payload_id > ? AND payload_id <= ?"
    ),
    "E": (
        "SELECT vector = to_tsvector('simple', ?) FROM attic_search "
        "WHERE payload_id = ?"
    ),
}

# The only shapes in which the verifier's two vector rules apply (PR 5.5c,
# security review round 1): ``vector IS NULL`` in the search check's two
# page reads (``Walker._nulltest``), and ``vector = to_tsvector(...)`` in
# its single-row comparison E (``Walker._equal``). Any other shape that
# reaches either rule is refused, however its operands read.
VECTOR_TEST_SHAPES: dict[str, str] = {
    json.dumps([text], ensure_ascii=False): reason
    for text, reason in (
        (
            "SELECT payload_id, vector IS NULL FROM attic_search WHERE payload_id <= ?",
            "the search rows of the verifier's first Attic page",
        ),
        (SEARCH_CANDIDATES["S"], "the search rows of a later Attic page"),
        (SEARCH_CANDIDATES["E"], "one stored vector against the builder's"),
    )
}


# The semantic index statements: PR 6.2 proved the
# vector class on them in fixtures, and PR 6.3 registered them at their
# producer sites in ``cairn.projection.pg_index``. PR 7.2 adds the pooled
# recall read (S3). ``IN (?)`` is the scope list.
_POOLED_GRADE = (
    "(2 - CASE WHEN s.identity = ? AND vector_dims(s.pooled)::bigint = ? "
    "THEN cosine_distance(s.pooled, ?::text::vector) END) / 2"
)
_CHUNK_DISTANCE = (
    "CASE WHEN vector_dims(c.embedding)::bigint = ? "
    "THEN cosine_distance(c.embedding, ?::text::vector) END"
)

_STATEMENT_DISTANCE = (
    "CASE WHEN vector_dims(q.embedding)::bigint = ? "
    "THEN cosine_distance(q.embedding, ?::text::vector) END"
)

# S1 to S3 score only what clearance, trust and time let the caller read; S4
# takes the ids of facts already admitted.
_READABLE = (
    "AND f.classification IN (?) AND f.trust IN (?) "
    "AND f.recorded_at <= ? AND (f.valid_from IS NULL OR f.valid_from <= ?) "
    "AND (f.valid_to IS NULL OR f.valid_to > ?) "
    "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
    "WHERE i.fact_id = f.fact_id AND i.invalidated_at <= ?)"
)

VECTOR_CANDIDATES = {
    "W1": "DELETE FROM fact_chunk WHERE fact_id = ?",
    "W2": "DELETE FROM fact_state WHERE fact_id = ?",
    "W3": "INSERT INTO fact_state (fact_id, identity, space, fingerprint, slot_count, pooled) "
    "VALUES (?, ?, ?, ?, ?, ?::text::vector)",
    "W4": "INSERT INTO fact_chunk (fact_id, ordinal, embedding) "
    "VALUES (?, ?, ?::text::vector)",
    "R1": "SELECT space, identity, fingerprint, slot_count, vector_dims(pooled) "
    "FROM fact_state WHERE fact_id = ?",
    "R2": "SELECT count(*), max(ordinal), min(vector_dims(embedding)), "
    "max(vector_dims(embedding)) FROM fact_chunk WHERE fact_id = ?",
    "A1": "SELECT f.fact_id, cairn.octets(f.body), s.space, s.identity, s.fingerprint, s.slot_count, vector_dims(s.pooled) "
    "FROM facts f LEFT JOIN fact_state s ON s.fact_id = f.fact_id "
    "WHERE f.realm_id = ? AND f.scope_segments = ?",
    "A2": "SELECT c.fact_id, count(*), max(c.ordinal), "
    "min(vector_dims(c.embedding)), max(vector_dims(c.embedding)) FROM fact_chunk c "
    "JOIN facts f ON f.fact_id = c.fact_id "
    "WHERE f.realm_id = ? AND f.scope_segments = ? GROUP BY c.fact_id",
    "C1": "DELETE FROM fact_chunk",
    "C2": "DELETE FROM fact_state",
    "M1": "SELECT 1 FROM fact_state WHERE space <> ? LIMIT 1",
    # Question vectors (recall v2): a fact's descriptor and its rows grouped
    # by source and stamp for the reuse check and the audit, their
    # replacement, the space check and the clear.
    "R3": "SELECT descriptor FROM fact_descriptors WHERE fact_id = ?",
    "R4": "SELECT source, space, identity, fingerprint, count(*), max(ordinal), "
    "min(vector_dims(embedding)), max(vector_dims(embedding)) FROM fact_question "
    "WHERE fact_id = ? GROUP BY source, space, identity, fingerprint",
    "W5": "DELETE FROM fact_question WHERE fact_id = ? AND source = ?",
    "W6": "INSERT INTO fact_question (fact_id, source, ordinal, space, identity, "
    "fingerprint, embedding) VALUES (?, ?, ?, ?, ?, ?, ?::text::vector)",
    "A3": "SELECT d.fact_id, d.descriptor FROM fact_descriptors d "
    "JOIN facts f ON f.fact_id = d.fact_id "
    "WHERE f.realm_id = ? AND f.scope_segments = ?",
    "A4": "SELECT q.fact_id, q.source, q.space, q.identity, q.fingerprint, "
    "count(*), max(q.ordinal), min(vector_dims(q.embedding)), "
    "max(vector_dims(q.embedding)) FROM fact_question q "
    "JOIN facts f ON f.fact_id = q.fact_id "
    "WHERE f.realm_id = ? AND f.scope_segments = ? "
    "GROUP BY q.fact_id, q.source, q.space, q.identity, q.fingerprint",
    # The audit's derived statements (statement vectors). The reuse check's
    # own read of them is the verifier's shape, which has two sites.
    "A5": "SELECT d.fact_id, d.descriptor FROM fact_derived_descriptors d "
    "JOIN facts f ON f.fact_id = d.fact_id "
    "WHERE d.recipe = ? AND f.realm_id = ? AND f.scope_segments = ?",
    "M2": "SELECT 1 FROM fact_question WHERE space <> ? LIMIT 1",
    "C0": "DELETE FROM fact_question",
    # Each distance has its own guard. Only S2 applies a similarity floor.
    "S1": "SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, "
    "CASE WHEN s.identity = ? THEN "
    f"(2 - (SELECT NULLIF(min({_CHUNK_DISTANCE}), 'NaN'::double precision) "
    "FROM fact_chunk c WHERE c.fact_id = s.fact_id)) / 2 END "
    "FROM fact_state s JOIN facts f ON f.fact_id = s.fact_id "
    f"WHERE f.realm_id = ? AND f.scope_segments IN (?) AND s.identity = ? {_READABLE}",
    "S2": f"SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, {_POOLED_GRADE} "
    "FROM fact_state s JOIN facts f ON f.fact_id = s.fact_id "
    "WHERE f.realm_id = ? AND f.scope_segments IN (?) AND s.identity = ? "
    f"AND {_POOLED_GRADE} > ?::double precision "
    f"AND {_POOLED_GRADE} <= '1'::double precision {_READABLE}",
    "S3": f"SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, {_POOLED_GRADE}, cairn.octets(f.body) "
    "FROM fact_state s JOIN facts f ON f.fact_id = s.fact_id "
    f"WHERE f.realm_id = ? AND f.scope_segments IN (?) AND s.identity = ? {_READABLE}",
    # Read by the ids of the facts recall chose, of one space and identity.
    "S4": "SELECT q.fact_id, "
    f"(2 - min({_STATEMENT_DISTANCE})) / 2 "
    "FROM fact_question q WHERE q.source = ? AND q.space = ? "
    "AND q.identity = ? AND q.fact_id IN (?) GROUP BY q.fact_id",
}


def _vector_shapes(*names: str) -> dict[str, str]:
    """Each named candidate's shape key, as ``shape_key`` gives it."""
    return {
        json.dumps(list(normalise(VECTOR_CANDIDATES[name])[0].segments)): name
        for name in names
    }


# The only shapes in which the vector class applies, as the Attic
# verifier's VECTOR_TEST_SHAPES (PR 5.5c): cosine_distance in the four
# searches alone, and a value for a vector column in the three inserts
# alone (the question vectors' W6 the third). A variant (another bound, another comparison, ON CONFLICT, a
# RETURNING) is another shape and is refused, however its operands read.
VECTOR_SEARCH_SHAPES = _vector_shapes("S1", "S2", "S3", "S4")
VECTOR_WRITE_SHAPES = _vector_shapes("W3", "W4", "W6")
VECTOR_WIDTH_SHAPES = _vector_shapes("R1", "R2", "R4", "A1", "A2", "A4")
# The embedding drift record's insert (D8): beside pooled retrieve, the one
# statement that binds a double precision, the lowest cosine it records.
DRIFT_RECORD_SHAPE = json.dumps(
    list(
        normalise(
            "INSERT INTO embedding_drift (space, state, detected_at, similarity, "
            "canary) VALUES (?, ?, ?, ?, ?)"
        )[0].segments
    )
)


@dataclass(frozen=True)
class Policy:
    """The lists the policy checks against; tests build a narrower one
    through ``replace`` to show an entry is what admits a shape."""

    node_rules: dict[str, dict[str, tuple[Any, ...]]]
    called: dict[str, str]
    helpers: dict[str, str]
    support: dict[str, str]
    collation_exceptions: dict[str, str]
    assignment_exceptions: dict[str, str]
    # Admits an unlisted built-in routine that has the listed properties,
    # and records it, so a new list can be drafted for review. Never used
    # by a test or by generation.
    discover: bool = False


def default_policy() -> Policy:
    return Policy(
        NODE_RULES,
        CALLED_FUNCTIONS,
        APPLICATION_HELPERS,
        SUPPORT_ROUTINES,
        COLLATION_EXCEPTIONS,
        ASSIGNMENT_EXCEPTIONS,
    )


# --- Catalogue lookups -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Routine:
    oid: int
    signature: str  # schema.name(argument types)
    schema: str
    language: str
    volatility: str
    security_definer: bool
    owner: int
    returns_set: bool
    variadic: int
    kind: str


class Catalogue:
    """Cached lookups on the resolving connection."""

    def __init__(self, connection: Any) -> None:
        self._c = connection
        self._routines: dict[int, Routine] = {}
        self._operators: dict[int, tuple[int, int, int, int]] = {}
        self._relations: dict[int, tuple[str, str, str]] = {}
        self._columns: dict[int, dict[int, tuple[str, int]]] = {}
        self._families: dict[int, list[tuple[int, str, int, int]]] = {}
        self._procs: dict[tuple[int, int, int], list[int]] = {}
        self.c_collation = self._one(
            "SELECT oid FROM pg_catalog.pg_collation WHERE collname = %s "
            "AND collnamespace = 'pg_catalog'::regnamespace",
            (C_COLLATION_NAME,),
        )
        self._search: dict[str, Any] = {}

    def _one(self, query: str, parameters: Any = None) -> Any:
        row = self._c.execute(query, parameters).fetchone()
        return None if row is None else row[0]

    def search_configuration(self) -> int | None:
        """The OID of ``SEARCH_CONFIGURATION``, by name and namespace."""
        if "configuration" not in self._search:
            namespace, name = SEARCH_CONFIGURATION
            self._search["configuration"] = self._one(
                "SELECT c.oid::bigint FROM pg_catalog.pg_ts_config c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.cfgnamespace "
                "WHERE n.nspname = %s AND c.cfgname = %s",
                (namespace, name),
            )
        return self._search["configuration"]  # type: ignore[no-any-return]

    def search_column(self) -> tuple[int, int] | None:
        """The search table's OID and its vector column's number, by name
        and namespace; None when the definition holds no such column."""
        if "column" not in self._search:
            schema, table = SEARCH_TABLE
            row = self._c.execute(
                "SELECT c.oid::bigint, a.attnum::bigint FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
                "WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r' "
                "AND a.attname = %s AND NOT a.attisdropped",
                (schema, table, SEARCH_COLUMN),
            ).fetchone()
            self._search["column"] = None if row is None else (row[0], row[1])
        return self._search["column"]  # type: ignore[no-any-return]

    def default_collation(self) -> int | None:
        """The OID of the database's default collation, which a bare text
        parameter carries, by name and namespace."""
        if "collation" not in self._search:
            self._search["collation"] = self._one(
                "SELECT oid::bigint FROM pg_catalog.pg_collation WHERE collname = %s "
                "AND collnamespace = 'pg_catalog'::regnamespace",
                (DEFAULT_COLLATION_NAME,),
            )
        return self._search["collation"]  # type: ignore[no-any-return]

    def routine(self, oid: int) -> Routine:
        found = self._routines.get(oid)
        if found is None:
            row = self._c.execute(
                "SELECT n.nspname::text || '.' || p.proname::text || '(' || "
                "coalesce((SELECT string_agg(pg_catalog.format_type(t, NULL), ',' "
                "ORDER BY o) FROM unnest(p.proargtypes::oid[]) WITH ORDINALITY "
                "AS a(t, o)), '') || ')', n.nspname::text, l.lanname::text, "
                "p.provolatile::text, p.prosecdef, p.proowner::oid::bigint, "
                "p.proretset, p.provariadic::oid::bigint, p.prokind::text "
                "FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "JOIN pg_catalog.pg_language l ON l.oid = p.prolang "
                "WHERE p.oid = %s",
                (oid,),
            ).fetchone()
            if row is None:
                raise PolicyRefusal("function", f"no routine {oid}")
            found = Routine(oid, *row)
            self._routines[oid] = found
        return found

    def operator(self, oid: int) -> tuple[int, int, int, int]:
        """oprcode, oprleft, oprright and oprnegate."""
        found = self._operators.get(oid)
        if found is None:
            row = self._c.execute(
                "SELECT oprcode::oid::bigint, oprleft::bigint, oprright::bigint, "
                "oprnegate::bigint FROM pg_catalog.pg_operator WHERE oid = %s",
                (oid,),
            ).fetchone()
            if row is None:
                raise PolicyRefusal("operator", f"no operator {oid}")
            found = tuple(row)
            self._operators[oid] = found
        return found

    def operator_families(self, oid: int) -> list[tuple[int, str, int, int]]:
        """Every B-tree and hash family the operator belongs to: family,
        access method, left and right type."""
        found = self._families.get(oid)
        if found is None:
            found = [
                tuple(row)
                for row in self._c.execute(
                    "SELECT o.amopfamily::bigint, a.amname::text, "
                    "o.amoplefttype::bigint, o.amoprighttype::bigint "
                    "FROM pg_catalog.pg_amop o "
                    "JOIN pg_catalog.pg_am a ON a.oid = o.amopmethod "
                    "WHERE o.amopopr = %s AND a.amname IN ('btree', 'hash') "
                    "ORDER BY 1, 3, 4",
                    (oid,),
                ).fetchall()
            ]
            self._families[oid] = found
        return found

    def family_procedures(self, family: int, left: int, right: int) -> list[int]:
        """Every support procedure the family declares for these types."""
        key = (family, left, right)
        found = self._procs.get(key)
        if found is None:
            found = [
                row[0]
                for row in self._c.execute(
                    "SELECT amproc::oid::bigint FROM pg_catalog.pg_amproc "
                    "WHERE amprocfamily = %s AND amproclefttype = %s "
                    "AND amprocrighttype = %s ORDER BY amprocnum",
                    key,
                ).fetchall()
            ]
            self._procs[key] = found
        return found

    def relation(self, oid: int) -> tuple[str, str, str]:
        """Schema, name and relkind."""
        found = self._relations.get(oid)
        if found is None:
            row = self._c.execute(
                "SELECT n.nspname::text, c.relname::text, c.relkind::text "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = %s",
                (oid,),
            ).fetchone()
            if row is None:
                raise PolicyRefusal("relation", f"no relation {oid}")
            found = tuple(row)
            self._relations[oid] = found
        return found

    def columns(self, oid: int) -> dict[int, tuple[str, int]]:
        found = self._columns.get(oid)
        if found is None:
            found = {
                number: (name, type_)
                for number, name, type_ in self._c.execute(
                    "SELECT attnum::bigint, attname::text, atttypid::bigint "
                    "FROM pg_catalog.pg_attribute WHERE attrelid = %s "
                    "AND attnum > 0 AND NOT attisdropped",
                    (oid,),
                ).fetchall()
            }
            self._columns[oid] = found
        return found

    def aggregate(self, oid: int) -> tuple[list[int], int]:
        """The aggregate's functions and its sort operator (0 if none)."""
        row = self._c.execute(
            "SELECT aggtransfn::oid::bigint, aggfinalfn::oid::bigint, "
            "aggcombinefn::oid::bigint, aggserialfn::oid::bigint, "
            "aggdeserialfn::oid::bigint, aggsortop::bigint "
            "FROM pg_catalog.pg_aggregate WHERE aggfnoid = %s",
            (oid,),
        ).fetchone()
        if row is None:
            raise PolicyRefusal("function", f"no aggregate {oid}")
        return [f for f in row[:5] if f], row[5]

    def table_opclasses(self, qualified: str) -> list[tuple[int, int, str]]:
        """Each index column's operator family, opcintype and method, for
        the table named ``schema.name``."""
        return [
            tuple(row)
            for row in self._c.execute(
                "SELECT oc.opcfamily::bigint, oc.opcintype::bigint, a.amname::text "
                "FROM pg_catalog.pg_index i "
                "CROSS JOIN LATERAL unnest(i.indclass::oid[]) AS k(cls) "
                "JOIN pg_catalog.pg_opclass oc ON oc.oid = k.cls "
                "JOIN pg_catalog.pg_am a ON a.oid = oc.opcmethod "
                "WHERE i.indrelid = %s::regclass ORDER BY 1, 2",
                (qualified,),
            ).fetchall()
        ]

    def is_vector_type(self, oid: int) -> bool:
        """Whether ``oid`` is pgvector's type: named ``VECTOR_TYPE_NAME``
        and a member of ``VECTOR_EXTENSION``, in whatever schema."""
        key = f"type {oid}"
        if key not in self._search:
            self._search[key] = bool(
                self._one(
                    "SELECT count(*) FROM pg_catalog.pg_type t "
                    "JOIN pg_catalog.pg_depend d ON d.objid = t.oid "
                    "AND d.classid = 'pg_catalog.pg_type'::regclass "
                    "AND d.refclassid = 'pg_catalog.pg_extension'::regclass "
                    "AND d.deptype = 'e' "
                    "JOIN pg_catalog.pg_extension e ON e.oid = d.refobjid "
                    "WHERE t.oid = %s AND t.typname = %s "
                    "AND e.extname = %s AND e.extversion = %s",
                    (oid, VECTOR_TYPE_NAME, *VECTOR_EXTENSION),
                )
            )
        return bool(self._search[key])

    def vector_member(self, routine: Routine) -> str | None:
        """The routine's name without its schema, ``name(argument types)``,
        when it is a member of ``VECTOR_EXTENSION``; None otherwise. An
        argument of a built-in type is named as ``format_type`` names it,
        one of the extension's own types by its name."""
        key = f"routine {routine.oid}"
        if key not in self._search:
            self._search[key] = self._one(
                "SELECT p.proname::text || '(' || coalesce((SELECT string_agg("
                "CASE WHEN t.typnamespace = 'pg_catalog'::regnamespace "
                "THEN pg_catalog.format_type(t.oid, NULL) ELSE t.typname::text END, "
                "',' ORDER BY a.o) FROM unnest(p.proargtypes::oid[]) WITH ORDINALITY "
                "AS a(t, o) JOIN pg_catalog.pg_type t ON t.oid = a.t), '') || ')' "
                "FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_depend d ON d.objid = p.oid "
                "AND d.classid = 'pg_catalog.pg_proc'::regclass "
                "AND d.refclassid = 'pg_catalog.pg_extension'::regclass "
                "AND d.deptype = 'e' "
                "JOIN pg_catalog.pg_extension e ON e.oid = d.refobjid "
                "WHERE p.oid = %s AND e.extname = %s AND e.extversion = %s",
                (routine.oid, *VECTOR_EXTENSION),
            )
        found = self._search[key]
        return None if found is None else str(found)

    def type_input(self, oid: int) -> int:
        return int(
            self._one(
                "SELECT typinput::oid::bigint FROM pg_catalog.pg_type WHERE oid = %s",
                (oid,),
            )
        )


# --- The walk ----------------------------------------------------------------


@dataclass
class Facts:
    """What one body shows, under the policy."""

    command: str = ""
    reads: set[str] = field(default_factory=set)
    writes: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    called: set[str] = field(default_factory=set)
    support: set[str] = field(default_factory=set)
    kinds: set[str] = field(default_factory=set)
    relations: set[str] = field(default_factory=set)
    parameters: dict[int, int] = field(default_factory=dict)  # paramid: type


class Walker:
    """Checks one stored body against a policy and collects its facts."""

    def __init__(
        self,
        catalogue: Catalogue,
        policy: Policy,
        shape_key: str,
        context: str = "statement",
    ) -> None:
        self.catalogue = catalogue
        self.policy = policy
        self.shape_key = shape_key
        # Which of CONTEXT_KINDS is walked: a statement's body, or a
        # catalogue expression, whose called functions are collected here.
        self.context = context
        self.expression_calls: set[int] = set()
        self.expression_arrays: set[int] = set()
        self.facts = Facts()
        self._queries: list[Node] = []
        self._arrays: set[int] = set()
        # The columns a listed INSERT ... SELECT copies from its source.
        self._copied: set[int] = set()
        # Depth inside an ONCONFLICTEXPR's exclRelTlist, the one place a
        # whole-row reference (excluded's) is admitted.
        self._excluded_tlist = 0
        # The to_tsvector calls at an admitted position, and their constant
        # configurations, by node identity (``_search``).
        self._search_calls: set[int] = set()
        self._search_configs: set[int] = set()
        # The search column read as the match's left operand (``_match``).
        self._search_vars: set[int] = set()
        # The nodes at an admitted vector position, by identity: a vector
        # column or cast to vector (decision 8).
        self._vector_ok: set[int] = set()
        # Width reads in the condition of a distance CASE.
        self._distance_widths: set[int] = set()
        # Whether the body calls cosine_distance (``body`` checks the shape).
        self._searched = False

    # entry
    def body(self, tree: Any) -> Facts:
        # A BEGIN ATOMIC body: a list of statements, each a list of queries.
        if (
            not isinstance(tree, list)
            or len(tree) != 1
            or not isinstance(tree[0], list)
            or len(tree[0]) != 1
            or not isinstance(tree[0][0], Node)
            or tree[0][0].kind != "QUERY"
        ):
            raise PolicyRefusal("one_statement", "the body is not one query")
        self.node(tree[0][0], top=True)
        if self._searched and self.shape_key not in VECTOR_SEARCH_SHAPES:
            raise PolicyRefusal("vector", f"{COSINE_DISTANCE} outside the two searches")
        if (
            FLOAT8_TYPE in self.facts.parameters.values()
            and VECTOR_SEARCH_SHAPES.get(self.shape_key) != "S2"
            and self.shape_key != DRIFT_RECORD_SHAPE
        ):
            raise PolicyRefusal(
                "type",
                "double precision parameter outside pooled retrieve and the "
                "drift record",
            )
        return self.facts

    def value(self, value: Any) -> None:
        if isinstance(value, Node):
            self.node(value)
        elif isinstance(value, list):
            for item in value:
                self.value(item)
        elif value is not None:
            raise PolicyRefusal("unaccounted_field", f"a bare value {value!r} walked")

    def node(self, node: Node, *, top: bool = False) -> None:
        rules = self._account(node)
        self.facts.kinds.add(node.kind)
        if self.context != "statement":
            self._expression(node, rules)
        elif node.kind == "QUERY":
            self._query(node, top)
            return
        else:
            check = getattr(self, "_" + node.kind.lower(), None)
            if check is not None:
                check(node)
        for name, value in node.fields:
            if rules[name][0] != "walk":
                continue
            inside = node.kind == "ONCONFLICTEXPR" and name == "exclRelTlist"
            self._excluded_tlist += inside
            try:
                self.value(value)
            finally:
                self._excluded_tlist -= inside

    def _account(self, node: Node) -> dict[str, tuple[Any, ...]]:
        """The kind is admitted in the context and every field accounted
        for."""
        rules = self.policy.node_rules.get(node.kind)
        if rules is None or node.kind not in CONTEXT_KINDS[self.context]:
            raise PolicyRefusal("node_kind", node.kind)
        for name, value in node.fields:
            rule = rules.get(name)
            if rule is None:
                raise PolicyRefusal("unaccounted_field", f"{node.kind}.{name}")
            if rule[0] == "value" and (
                isinstance(value, list | Node | Ids | Datum) or value not in rule[1]
            ):
                raise PolicyRefusal("field_value", f"{node.kind}.{name} = {value!r}")
        return rules

    # types, functions, collations
    def type_(self, oid: int, where: str) -> None:
        if oid not in SCALAR_TYPES:
            raise PolicyRefusal("type", f"{where}: type {oid}")

    def collation(self, collid: int, where: str) -> None:
        if collid in (0, self.catalogue.c_collation):
            return
        if self.shape_key in self.policy.collation_exceptions:
            return
        raise PolicyRefusal("collation", f"{where}: collation {collid}")

    def called(self, oid: int, how: str) -> None:
        routine = self.catalogue.routine(oid)
        if routine.signature in self.policy.helpers:
            if not (
                routine.schema == "cairn"
                and routine.language == "sql"
                and routine.volatility == "i"
                and not routine.security_definer
                and not routine.returns_set
                and routine.kind == "f"
            ):
                raise PolicyRefusal("function", f"helper {routine.signature} changed")
            self.facts.called.add(routine.signature)
            return
        member = self.catalogue.vector_member(routine)
        if member is not None:
            if member not in EXTENSION_FUNCTIONS:
                raise PolicyRefusal("function", f"{how}: extension {member}")
            self._extension_routine(routine, member)
            self.facts.called.add("vector:" + member)
            return
        if routine.signature not in self.policy.called and not self.policy.discover:
            raise PolicyRefusal("function", f"{how}: {routine.signature}")
        self._builtin(routine)
        if routine.volatility not in ("i", "s"):
            raise PolicyRefusal("function", f"{routine.signature} is volatile")
        if routine.returns_set or routine.variadic:
            raise PolicyRefusal("function", f"{routine.signature} set or variadic")
        self.facts.called.add(routine.signature)

    def support(self, oid: int, how: str) -> None:
        routine = self.catalogue.routine(oid)
        member = self.catalogue.vector_member(routine)
        if member is not None:
            if member not in EXTENSION_SUPPORT:
                raise PolicyRefusal("support_routine", f"{how}: extension {member}")
            self._extension_routine(routine, member)
            self.facts.support.add("vector:" + member)
            return
        if routine.signature not in self.policy.support and not self.policy.discover:
            raise PolicyRefusal("support_routine", f"{how}: {routine.signature}")
        self._builtin(routine)
        self.facts.support.add(routine.signature)

    @staticmethod
    def _extension_routine(routine: Routine, member: str) -> None:
        """Decision 8: a listed member of pgvector is C, owned by the
        bootstrap superuser, not SECURITY DEFINER, immutable, and neither
        set-returning nor variadic."""
        if not (
            routine.language == "c"
            and routine.owner == BOOTSTRAP_SUPERUSER
            and not routine.security_definer
            and routine.volatility == "i"
            and not routine.returns_set
            and not routine.variadic
        ):
            raise PolicyRefusal("function", f"extension {member} changed")

    @staticmethod
    def _builtin(routine: Routine) -> None:
        if not (
            routine.schema == "pg_catalog"
            and routine.language == INTERNAL_LANGUAGE
            and routine.owner == BOOTSTRAP_SUPERUSER
            and not routine.security_definer
        ):
            raise PolicyRefusal("function", f"{routine.signature} is not built in")

    def operator(self, opno: int, opfuncid: int | None, how: str) -> None:
        """The operator's function is called; every B-tree and hash family
        it belongs to gives support procedures for its types, and a hash
        family also each operand's own same-type procedures."""
        code, left, right, _negator = self.catalogue.operator(opno)
        if self.catalogue.vector_member(self.catalogue.routine(code)) is not None:
            raise PolicyRefusal("operator", f"{how}: an operator of extension vector")
        if opfuncid is not None and opfuncid != code:
            raise PolicyRefusal("function", f"{how}: operator {opno} function")
        self.called(code, how)
        self.families(opno, how)

    def families(self, opno: int, how: str) -> None:
        for family, method, left, right in self.catalogue.operator_families(opno):
            pairs = {(left, right)}
            if method == "hash" and left != right:
                pairs |= {(left, left), (right, right)}
            for pair in sorted(pairs):
                for proc in self.catalogue.family_procedures(family, *pair):
                    self.support(proc, f"{method} family of {how}")

    def _expression(self, node: Node, rules: dict[str, tuple[Any, ...]]) -> None:
        """Each read field of a catalogue expression's node: a type one of
        SCALAR_TYPES, a column of the expression's own table, a collation
        none or C, and each function called, directly or through its
        operator, collected for the caller's schema rule. A read field with
        no reader here refuses the expression."""
        for name, value in node.fields:
            if rules[name][0] != "read":
                continue
            if name in _EXPRESSION_TYPE_FIELDS:
                self.type_(value, f"{node.kind}.{name}")
            elif name in ("varcollid", "inputcollid"):
                self.collation_known(value)
            elif name == "varno":
                if value not in _EXPRESSION_VARNOS.get(self.context, {1}):
                    raise PolicyRefusal("relation", f"{self.context}: varno {value}")
            elif name == "varattno":
                if not isinstance(value, int) or value <= 0:
                    raise PolicyRefusal("system_column", self.context)
            elif name == "varlevelsup":
                if value != 0:
                    raise PolicyRefusal("field_value", f"VAR.varlevelsup = {value!r}")
            elif name == "funcid":
                self.expression_calls.add(value)
            elif name == "opno":
                code = self.catalogue.operator(value)[0]
                if node.get("opfuncid") != code:
                    raise PolicyRefusal("function", f"operator {value} function")
                self.expression_calls.add(code)
            elif name == "opfuncid":
                pass  # read with opno
            elif name == "vartypmod":
                if value != -1:
                    raise PolicyRefusal("field_value", f"VAR.vartypmod = {value!r}")
            elif name == "resulttype":
                if value != JSON_TYPE:
                    raise PolicyRefusal(
                        "type", f"cast result {value} in {self.context}"
                    )
            elif name == "array_typeid":
                element = ARRAY_TYPES.get(value)
                if element is None or element != node.get("element_typeid"):
                    raise PolicyRefusal("type", "array type")
                if value not in EXPRESSION_ARRAY_TYPES:
                    raise PolicyRefusal(
                        "type",
                        f"array type {SCALAR_TYPES[element]}[] in {self.context}",
                    )
                self.expression_arrays.add(value)
            elif name == "element_typeid":
                self.type_(value, "array element")
            else:
                raise PolicyRefusal(
                    "unaccounted_field", f"{node.kind}.{name} in {self.context}"
                )

    def relation(self, oid: int, relkind_ok: str = "r") -> str:
        """A plain table (``relkind_ok``) in one of the two Cairn schemas.
        The definition digest, compared when the resolver starts, is what
        excludes a table outside the manifest."""
        schema, name, relkind = self.catalogue.relation(oid)
        qualified = f"{schema}.{name}"
        if schema not in CAIRN_SCHEMAS or relkind != relkind_ok:
            raise PolicyRefusal("relation", f"{qualified} ({relkind})")
        self.facts.relations.add(qualified)
        return qualified

    # kinds
    def _query(self, node: Node, top: bool) -> None:
        command = COMMAND_TYPES.get(node.get("commandType"))
        if command is None or (not top and command != "select"):
            raise PolicyRefusal("command_type", str(node.get("commandType")))
        if node.get("hasModifyingCTE"):
            raise PolicyRefusal("data_modifying_cte")
        if node.get("hasForUpdate") or node.get("rowMarks") is not None:
            raise PolicyRefusal("row_lock")
        if node.get("cteList") is not None:
            raise PolicyRefusal("cte")
        if top:
            self.facts.command = command
        self._queries.append(node)
        try:
            arms = self._set_operation(node) | self._insert_source(node, command)
            if command in ("insert", "update"):
                self._assignments(node, command)
            self._range_table(node, command, arms)
            rules = self.policy.node_rules["QUERY"]
            for name, value in node.fields:
                if rules[name][0] == "walk":
                    self.value(value)
            self._sort_keys(node)
        finally:
            self._queries.pop()

    def _entry(self, query: Node, index: int) -> Node:
        rtable = query.get("rtable") or []
        if not 1 <= index <= len(rtable):
            raise PolicyRefusal("relation", f"range-table index {index}")
        entry: Node = rtable[index - 1]
        return entry

    def _is_excluded(self, query: Node, index: int) -> bool:
        conflict = query.get("onConflict")
        return conflict is not None and conflict.get("exclRelIndex") == index

    def _assignments(self, query: Node, command: str) -> None:
        """Round 1 answer 4, round 2 answer 2: every assigned value is a
        bare parameter, a constant or a column of a manifest table or of
        excluded, each of the column's type."""
        result = query.get("resultRelation")
        entry = self._entry(query, result)
        columns = self.catalogue.columns(entry.get("relid"))
        if command == "insert":
            fromlist = query.get("jointree").get("fromlist")
            if fromlist and self.shape_key not in self.policy.assignment_exceptions:
                raise PolicyRefusal("assignment", "INSERT reads a range-table entry")
        targets = [t for t in query.get("targetList") or [] if not t.get("resjunk")]
        conflict = query.get("onConflict")
        if conflict is not None:
            targets += [
                t for t in conflict.get("onConflictSet") or [] if not t.get("resjunk")
            ]
        values = {id(t) for t in query.get("targetList") or []}
        for target in targets:
            column = columns.get(target.get("resno"))
            if column is None:
                raise PolicyRefusal("assignment", "no such column")
            if (entry.get("relid"), target.get("resno")) == (
                self.catalogue.search_column()
            ):
                self._search_assigned(
                    target.get("expr"), command == "insert" and id(target) in values
                )
                continue
            if self.catalogue.is_vector_type(column[1]):
                self._vector_assigned(
                    target.get("expr"),
                    column[0],
                    command == "insert" and id(target) in values,
                )
                continue
            self._assigned(query, target.get("expr"), column)

    def _search_assigned(self, expr: Any, inserted: bool) -> None:
        """Decision 19(c): the search table's vector column, by relation OID
        and column number, takes exactly one value: a to_tsvector call
        (``_search`` checks its arguments), as an INSERT's VALUES item.
        A bare parameter, constant or column (excluded's included), an ON
        CONFLICT or UPDATE assignment, and any other expression are
        refused here, before the walk reaches them."""
        if not inserted:
            raise PolicyRefusal(
                "assignment", f"column {SEARCH_COLUMN}: only an INSERT's VALUES"
            )
        if not (
            isinstance(expr, Node)
            and expr.kind == "FUNCEXPR"
            and self.catalogue.routine(expr.get("funcid")).signature == TO_TSVECTOR
        ):
            raise PolicyRefusal(
                "assignment", f"column {SEARCH_COLUMN}: only {TO_TSVECTOR}"
            )
        self._search_calls.add(id(expr))

    def _vector_assigned(self, expr: Any, name: str, inserted: bool) -> None:
        """Decision 8: a column of pgvector's type takes exactly one value,
        as an INSERT's VALUES item: a bare text parameter cast to vector,
        with the cast checked by ``_coerceviaio``. Only
        in W3's, W4's and W6's shapes (``VECTOR_WRITE_SHAPES``)."""
        if not inserted:
            raise PolicyRefusal("assignment", f"column {name}: only an INSERT's VALUES")
        if not (isinstance(expr, Node) and expr.kind == "COERCEVIAIO"):
            raise PolicyRefusal(
                "assignment", f"column {name}: only a text parameter cast"
            )
        if self.shape_key not in VECTOR_WRITE_SHAPES:
            raise PolicyRefusal("vector", f"column {name}: outside the vector inserts")
        self._vector_ok.add(id(expr))

    def _assigned(self, query: Node, expr: Any, column: tuple[str, int]) -> None:
        name, wanted = column
        if isinstance(expr, Node):
            if expr.kind == "PARAM" and expr.get("paramtype") == wanted:
                return
            if expr.kind == "CONST" and expr.get("consttype") == wanted:
                return
            if (
                expr.kind == "VAR"
                and expr.get("varlevelsup") == 0
                and expr.get("vartype") == wanted
                and expr.get("varattno") > 0
            ):
                index = expr.get("varno")
                entry = self._entry(query, index)
                if entry.get("rtekind") == RTE_RELATION and (
                    entry.get("relkind") == "r" or self._is_excluded(query, index)
                ):
                    return
        if self.shape_key in self.policy.assignment_exceptions:
            if _result_type(expr) == wanted and all(
                p.get("paramtype") == wanted for p in _nodes(expr, "PARAM")
            ):
                return
        raise PolicyRefusal("assignment", f"column {name}")

    def _set_operation(self, query: Node) -> frozenset[int]:
        """A UNION of two arms, and nothing else, over the query: the range
        table holds exactly the two arms and the join tree is empty; each
        result column is of an admitted type and, for text, collation C;
        each arm's output column is a bare column reference of exactly that
        type and collation, so a coercion the server adds to reconcile the
        arms is refused; the group clauses by which UNION de-duplicates
        dispatch through the support-routine rule. The arms' queries are
        walked with the range table, under the whole policy. Returns the
        arms' range-table indexes."""
        operation = query.get("setOperations")
        if operation is None:
            return frozenset()
        if not isinstance(operation, Node) or operation.kind != "SETOPERATIONSTMT":
            raise PolicyRefusal("set_operation", "not a set-operation node")
        self._account(operation)
        if operation.get("op") != SETOP_UNION:
            raise PolicyRefusal(
                "set_operation", f"operation {operation.get('op')}: only UNION"
            )
        arms = []
        for side in ("larg", "rarg"):
            reference = operation.get(side)
            if not isinstance(reference, Node) or reference.kind != "RANGETBLREF":
                raise PolicyRefusal("set_operation", "a nested set operation")
            arms.append(reference.get("rtindex"))
        rtable = query.get("rtable") or []
        if sorted(arms) != list(range(1, len(rtable) + 1)):
            raise PolicyRefusal("set_operation", "the range table is not the two arms")
        tree = query.get("jointree")
        if (
            tree is None
            or tree.get("fromlist") is not None
            or tree.get("quals") is not None
            or query.get("rteperminfos") is not None
        ):
            raise PolicyRefusal("set_operation", "the query reads beside its arms")
        types, typmods, collations = (
            operation.get("colTypes"),
            operation.get("colTypmods"),
            operation.get("colCollations"),
        )
        if not all(isinstance(x, Ids) for x in (types, typmods, collations)) or not (
            len(types.values) == len(typmods.values) == len(collations.values)
        ):
            raise PolicyRefusal("set_operation", "column lists of different lengths")
        width = len(types.values)
        for type_, typmod, collation in zip(
            types.values, typmods.values, collations.values, strict=True
        ):
            self.type_(type_, "set-operation column")
            if typmod != -1:
                raise PolicyRefusal("set_operation", f"column type modifier {typmod}")
            if type_ == TEXT_TYPE:
                self.collation(collation, "set-operation column")
            elif collation != 0:
                raise PolicyRefusal("collation", f"set-operation column {collation}")
        for index in arms:
            entry = rtable[index - 1]
            if entry.get("rtekind") != RTE_SUBQUERY:
                raise PolicyRefusal("set_operation", "an arm that is not a sub-select")
            arm = entry.get("subquery")
            outputs = [
                t.get("expr")
                for t in (arm.get("targetList") or [])
                if not t.get("resjunk")
            ]
            if len(outputs) != width:
                raise PolicyRefusal("set_operation_column", "arm width")
            for column, (expr, type_, collation) in enumerate(
                zip(outputs, types.values, collations.values, strict=True), start=1
            ):
                if not (
                    isinstance(expr, Node)
                    and expr.kind == "VAR"
                    and expr.get("varlevelsup") == 0
                    and expr.get("vartype") == type_
                    and expr.get("varcollid") == collation
                ):
                    found = expr.kind if isinstance(expr, Node) else repr(expr)
                    raise PolicyRefusal(
                        "set_operation_column",
                        f"arm {index} column {column} is {found}, not a column of type {type_}",
                    )
        keys = operation.get("groupClauses") or []
        if operation.get("all"):
            if keys:
                raise PolicyRefusal("set_operation", "UNION ALL with group clauses")
        elif len(keys) != width:
            raise PolicyRefusal("set_operation", "UNION without a key per column")
        for key in keys:
            for opno in (key.get("eqop"), key.get("sortop")):
                if opno:
                    code = self.catalogue.operator(opno)[0]
                    self.support(code, "set-operation key")
                    self.families(opno, "set-operation key")
        return frozenset(arms)

    def _insert_source(self, query: Node, command: str) -> frozenset[int]:
        """The range-table index of the sub-select that a listed INSERT ...
        SELECT writes from. It is that INSERT's one source, and it is walked
        with the range table, under the whole policy. A source column that is
        assigned as it stands may have any collation: an assignment compares
        nothing, and the value takes the target column's collation."""
        if (
            command != "insert"
            or self.shape_key not in self.policy.assignment_exceptions
        ):
            return frozenset()
        source = query.get("jointree").get("fromlist") or []
        if not source:
            return frozenset()
        if len(source) != 1 or source[0].kind != "RANGETBLREF":
            raise PolicyRefusal("assignment", "INSERT reads more than one source")
        index = source[0].get("rtindex")
        self._copied |= {
            id(target.get("expr"))
            for target in query.get("targetList") or []
            if target.get("expr").kind == "VAR"
            and target.get("expr").get("varno") == index
        }
        return frozenset({index})

    def _range_table(self, query: Node, command: str, arms: frozenset[int]) -> None:
        result = query.get("resultRelation")
        for index, entry in enumerate(query.get("rtable") or [], start=1):
            kind = entry.get("rtekind")
            if kind == RTE_FUNCTION:
                raise PolicyRefusal("function_in_from")
            if kind == RTE_SUBQUERY:
                if index not in arms:
                    raise PolicyRefusal("range_table_entry", "a sub-select in FROM")
                if (
                    entry.get("relid")
                    or entry.get("rellockmode")
                    or entry.get("perminfoindex")
                    or entry.get("relkind") is not None
                ):
                    raise PolicyRefusal("set_operation", "an arm entry with a relation")
                continue
            if kind == RTE_JOIN:
                if entry.get("jointype") not in JOIN_TYPES:
                    raise PolicyRefusal("join", str(entry.get("jointype")))
                continue
            if kind != RTE_RELATION:
                raise PolicyRefusal("range_table_entry", f"kind {kind}")
            if entry.get("rellockmode") not in LOCK_MODES:
                raise PolicyRefusal("row_lock", f"lock mode {entry.get('rellockmode')}")
            if self._is_excluded(query, index):
                # excluded: the written table, marked as a composite.
                if entry.get("relkind") != "c":
                    raise PolicyRefusal("relation", "excluded is not the composite")
                self.relation(entry.get("relid"))
                continue
            if entry.get("relkind") != "r":
                raise PolicyRefusal("relation", f"relkind {entry.get('relkind')}")
            self.relation(entry.get("relid"))
        for info in query.get("rteperminfos") or []:
            qualified = self.relation(info.get("relid"))
            perms = info.get("requiredPerms")
            if perms & ~(ACL_INSERT | ACL_SELECT | ACL_UPDATE | ACL_DELETE):
                raise PolicyRefusal("permission", str(perms))
            if perms & ACL_SELECT:
                self.facts.reads.add(qualified)
            columns = self.catalogue.columns(info.get("relid"))

            def names(
                ids: Ids, columns: dict[int, tuple[str, int]] = columns
            ) -> set[str]:
                return {columns[b - COLUMN_BIT_OFFSET][0] for b in ids.values}

            writes = self.facts.writes
            if perms & ACL_INSERT:
                writes.setdefault(qualified, {}).setdefault("insert", set()).update(
                    names(info.get("insertedCols"))
                )
            if perms & ACL_UPDATE:
                writes.setdefault(qualified, {}).setdefault("update", set()).update(
                    names(info.get("updatedCols"))
                )
            if perms & ACL_DELETE:
                writes.setdefault(qualified, {}).setdefault("delete", set())
        if result:
            self._entry(query, result)

    def _sort_keys(self, query: Node) -> None:
        """Sort, group and distinct keys: each operator's function, its
        families' support, and the key's collation."""
        targets = {t.get("ressortgroupref"): t for t in query.get("targetList") or []}
        for clause in ("sortClause", "groupClause", "distinctClause"):
            for key in query.get(clause) or []:
                target = targets.get(key.get("tleSortGroupRef"))
                if target is None:
                    raise PolicyRefusal("sort_key", "no target entry")
                if _result_type(target.get("expr")) == TEXT_TYPE:
                    self.collation(_collation(target.get("expr")), "sort key")
                for opno in (key.get("eqop"), key.get("sortop")):
                    if opno:
                        code = self.catalogue.operator(opno)[0]
                        self.support(code, "sort or group key")
                        self.families(opno, "sort or group key")

    def _rangetblentry(self, node: Node) -> None:
        """Checked with its query, which knows the excluded entry. A join's
        alias list names every column of both sides: an entry of a vector
        column there defines the join's column and reads nothing, so it is
        admitted; a reference through the join stays a read (decision 8)."""
        if node.get("rtekind") == RTE_JOIN:
            for var in node.get("joinaliasvars") or []:
                if (
                    isinstance(var, Node)
                    and var.kind == "VAR"
                    and self.catalogue.is_vector_type(var.get("vartype"))
                ):
                    self._vector_ok.add(id(var))

    def _rtepermissioninfo(self, node: Node) -> None:
        pass  # read with its query

    def _joinexpr(self, node: Node) -> None:
        if node.get("jointype") not in JOIN_TYPES:
            raise PolicyRefusal("join", str(node.get("jointype")))

    def _var(self, node: Node) -> None:
        level = node.get("varlevelsup")
        if level >= len(self._queries):
            raise PolicyRefusal("relation", "a column of no query")
        query = self._queries[-1 - level]
        index, number = node.get("varno"), node.get("varattno")
        entry = self._entry(query, index)
        if number < 0:
            raise PolicyRefusal("system_column")
        if number == 0:
            # A whole row: only excluded's, and only in the ON CONFLICT
            # clause's own target list for excluded (exclRelTlist).
            if not (self._excluded_tlist and self._is_excluded(query, index)):
                raise PolicyRefusal("type", "a whole-row reference")
            return
        if entry.get("rtekind") == RTE_RELATION:
            columns = self.catalogue.columns(entry.get("relid"))
            if columns.get(number, ("", -1))[1] != node.get("vartype"):
                raise PolicyRefusal("type", "a column of another type")
        elif entry.get("rtekind") == RTE_SUBQUERY:
            # A set operation's result column, read through its left arm.
            outputs = [
                t.get("expr")
                for t in (entry.get("subquery").get("targetList") or [])
                if not t.get("resjunk")
            ]
            if not 1 <= number <= len(outputs) or (
                _result_type(outputs[number - 1]) != node.get("vartype")
            ):
                raise PolicyRefusal("type", "a set-operation column of another type")
        typmod = node.get("vartype"), node.get("vartypmod")
        if self.catalogue.is_vector_type(typmod[0]):
            # An untyped vector at a known function or in a join's aliases.
            if typmod[1] != EMBEDDING_TYPMOD:
                raise PolicyRefusal("field_value", f"VAR.vartypmod = {typmod[1]!r}")
            if id(node) not in self._vector_ok:
                raise PolicyRefusal("type", "a vector column outside cosine_distance")
        else:
            if typmod[1] != -1:
                raise PolicyRefusal("field_value", f"VAR.vartypmod = {typmod[1]!r}")
            if id(node) not in self._search_vars:
                self.type_(node.get("vartype"), "column")
        if id(node) not in self._copied:
            self.collation_known(node.get("varcollid"))

    def collation_known(self, collid: int) -> None:
        # A column's own collation: C for text (PR A), none otherwise.
        if collid not in (0, self.catalogue.c_collation):
            raise PolicyRefusal("collation", f"column collation {collid}")

    def _param(self, node: Node) -> None:
        paramid, paramtype = node.get("paramid"), node.get("paramtype")
        if paramtype not in PARAMETER_TYPES:
            raise PolicyRefusal("type", f"parameter {paramid}: type {paramtype}")
        known = self.facts.parameters.setdefault(paramid, paramtype)
        if known != paramtype:
            raise PolicyRefusal("type", f"parameter {paramid} has two types")

    def _const(self, node: Node) -> None:
        consttype = node.get("consttype")
        if id(node) not in self._search_configs:
            self.type_(consttype, "constant")
        self.support(self.catalogue.type_input(consttype), "a constant's type input")

    def _search_operands(self, node: Node, *fields: str) -> None:
        """Decision 19(a): no vector or configuration is an operand of a
        comparison or any other operator, before the operator is looked at."""
        for arg in [a for name in fields or ("args",) for a in node.get(name) or []]:
            found = _result_type(arg)
            if found in (TSVECTOR_TYPE, REGCONFIG_TYPE, TSQUERY_TYPE):
                raise PolicyRefusal("type", f"{node.kind} operand: type {found}")

    def _opexpr(self, node: Node) -> None:
        code = self.catalogue.operator(node.get("opno"))[0]
        signature = self.catalogue.routine(code).signature
        if signature == VECTOR_MATCH:
            self._match(node)
        elif signature == VECTOR_EQUAL:
            self._equal(node)
        else:
            self._search_operands(node)
        self.operator(node.get("opno"), node.get("opfuncid"), "operator")
        self.type_(node.get("opresulttype"), "operator result")
        self._input_collation(node)

    def _input_collation(self, node: Node) -> None:
        args = node.get("args") or []
        if any(_result_type(a) == TEXT_TYPE for a in args):
            self.collation(node.get("inputcollid"), node.kind)

    def _scalararrayopexpr(self, node: Node) -> None:
        self._search_operands(node)
        args = node.get("args") or []
        if (
            len(args) != 2
            or not isinstance(args[1], Node)
            or args[1].kind != "ARRAYEXPR"
        ):
            raise PolicyRefusal("array", "a comparison with no IN list")
        self._arrays.add(id(args[1]))
        opno = node.get("opno")
        self.operator(opno, node.get("opfuncid"), "IN list")
        # A long list may be hashed, and NOT IN uses the negator's function.
        negator = self.catalogue.operator(opno)[3]
        if negator:
            self.support(self.catalogue.operator(negator)[0], "IN list negator")
            self.families(negator, "IN list negator")
        if _result_type(args[0]) == TEXT_TYPE:
            self.collation(node.get("inputcollid"), node.kind)

    def _arrayexpr(self, node: Node) -> None:
        if id(node) not in self._arrays:
            raise PolicyRefusal("array", "an array outside an IN list")
        element = node.get("element_typeid")
        if ARRAY_TYPES.get(node.get("array_typeid")) != element:
            raise PolicyRefusal("type", "array type")
        self.type_(element, "array element")

    def _coerceviaio(self, node: Node) -> None:
        """Decision 8: in a statement, the one I/O cast is a bare text
        parameter's to pgvector's type, at a vector position, through the
        type's input routine."""
        result = node.get("resulttype")
        if not self.catalogue.is_vector_type(result):
            raise PolicyRefusal("type", f"cast result {result}")
        if id(node) not in self._vector_ok:
            raise PolicyRefusal("type", "a cast to vector outside a vector position")
        arg = node.get("arg")
        if not (
            isinstance(arg, Node)
            and arg.kind == "PARAM"
            and arg.get("paramtype") == TEXT_TYPE
        ):
            raise PolicyRefusal(
                "type", "a cast to vector of anything but a text parameter"
            )
        self.support(self.catalogue.type_input(result), "the cast's input")

    def _caseexpr(self, node: Node) -> None:
        """Admit the distance cases. The search shapes pin the guards."""
        clauses = node.get("args") or []
        fallback = node.get("defresult")
        if (
            node.get("casetype") != FLOAT8_TYPE
            or node.get("casecollid") != 0
            or len(clauses) != 1
            or not isinstance(clauses[0], Node)
            or clauses[0].kind != "CASEWHEN"
            or not isinstance(fallback, Node)
            or fallback.kind != "CONST"
            or fallback.get("constisnull") is not True
        ):
            raise PolicyRefusal("node_kind", "CASEEXPR")
        result = clauses[0].get("result")
        if (
            VECTOR_SEARCH_SHAPES.get(self.shape_key) == "S1"
            and isinstance(result, Node)
            and result.kind == "OPEXPR"
        ):
            # S1 guards the correlated subquery with the state identity.
            return
        if (
            not isinstance(result, Node)
            or result.kind != "FUNCEXPR"
            or self.catalogue.vector_member(
                self.catalogue.routine(result.get("funcid"))
            )
            != COSINE_DISTANCE
        ):
            raise PolicyRefusal("node_kind", "CASEEXPR")
        self._distance_widths.update(
            id(call) for call in _nodes(clauses[0].get("expr"), "FUNCEXPR")
        )

    def _nullifexpr(self, node: Node) -> None:
        if VECTOR_SEARCH_SHAPES.get(self.shape_key) != "S1":
            raise PolicyRefusal("node_kind", "NULLIFEXPR")
        code, left, right, _ = self.catalogue.operator(node.get("opno"))
        if (
            code != node.get("opfuncid")
            or (left, right, node.get("opresulttype")) != (FLOAT8_TYPE,) * 3
            or self.catalogue.routine(code).signature
            != "pg_catalog.float8eq(double precision,double precision)"
        ):
            raise PolicyRefusal("operator", "NULLIF distance equality")
        # Scalar NULLIF calls equality directly. It has no hash or sort key.
        self.called(code, "NULLIF distance equality")

    def _funcexpr(self, node: Node) -> None:
        routine = self.catalogue.routine(node.get("funcid"))
        signature = routine.signature
        if signature in (TO_TSVECTOR, VECTOR_LENGTH, WEBSEARCH_TO_TSQUERY):
            self._search(node, signature)
            return
        member = self.catalogue.vector_member(routine)
        if member == COSINE_DISTANCE:
            # A vector column, then a text parameter cast: nothing else.
            args = node.get("args") or []
            if not (
                len(args) == 2
                and isinstance(args[0], Node)
                and args[0].kind == "VAR"
                and isinstance(args[1], Node)
                and args[1].kind == "COERCEVIAIO"
            ):
                raise PolicyRefusal(
                    "function", f"{COSINE_DISTANCE}: a vector column, then a cast"
                )
            # The shape is checked once the walk has checked every operand.
            self._searched = True
            self._vector_ok.update((id(args[0]), id(args[1])))
        elif member == VECTOR_DIMS:
            if (
                self.shape_key not in VECTOR_WIDTH_SHAPES
                and id(node) not in self._distance_widths
            ):
                raise PolicyRefusal(
                    "vector", f"{VECTOR_DIMS} outside coverage and reuse"
                )
            args = node.get("args") or []
            if len(args) != 1 or not isinstance(args[0], Node) or args[0].kind != "VAR":
                raise PolicyRefusal("function", f"{VECTOR_DIMS}: a vector column")
            self._vector_ok.add(id(args[0]))
        self.called(node.get("funcid"), "function call")
        self.type_(node.get("funcresulttype"), "function result")
        self._input_collation(node)

    def _nulltest(self, node: Node) -> None:
        """PR 5.5c: a null test of the search table's vector column, read in
        its own query, admits that column only in one of the verifier's
        page reads (``VECTOR_TEST_SHAPES``), and is refused in any other
        shape. The test gives a boolean and carries no lexeme; any other
        vector stays refused by the column rule."""
        arg = node.get("arg")
        if not (isinstance(arg, Node) and self._search_column(arg)):
            return
        if self.shape_key not in VECTOR_TEST_SHAPES:
            raise PolicyRefusal(
                "search", f"{SEARCH_COLUMN} IS NULL outside the verifier's page reads"
            )
        self._search_vars.add(id(arg))

    def _search(self, node: Node, signature: str) -> None:
        """Decision 19(a), (b) and (d). length(tsvector) takes exactly one
        argument, a to_tsvector call, which it admits, and is C's sole
        target in a table-free SELECT of one row (``_compute_only``);
        to_tsvector is
        admitted only there, as the search column's INSERT value
        (``_search_assigned``) and as the right operand of the verifier's
        comparison (``_equal``, PR 5.5c), with exactly two arguments: a non-NULL
        regconfig constant whose value is the OID of pg_catalog.simple, and
        one bare text parameter. Its input collation is the database's
        default, the one a bare text parameter carries, which
        ``_input_collation`` refuses everywhere else; to_tsvector alone
        takes it. Each is still held to the function rule. Design note 4,
        decision 4: websearch_to_tsquery is held to the same arguments and
        collation, admitted only as the match's right operand (``_match``),
        and its result is the one tsquery a statement may hold."""
        self.called(node.get("funcid"), "function call")
        args = node.get("args") or []
        if signature == VECTOR_LENGTH:
            if node.get("funcresulttype") != INTEGER_TYPE:
                raise PolicyRefusal("search", f"{signature} result")
            if not (
                len(args) == 1
                and isinstance(args[0], Node)
                and args[0].kind == "FUNCEXPR"
                and self.catalogue.routine(args[0].get("funcid")).signature
                == TO_TSVECTOR
            ):
                raise PolicyRefusal("search", f"{signature} of no {TO_TSVECTOR}")
            self._compute_only(node, signature)
            self._search_calls.add(id(args[0]))
            return
        if id(node) not in self._search_calls:
            raise PolicyRefusal(
                "search",
                f"{signature} outside the vector's INSERT value, length() "
                "and the verifier's comparison"
                if signature == TO_TSVECTOR
                else f"{signature} outside the match's right operand",
            )
        result = TSVECTOR_TYPE if signature == TO_TSVECTOR else TSQUERY_TYPE
        if node.get("funcresulttype") != result or len(args) != 2:
            raise PolicyRefusal("search", f"{signature} arguments")
        configuration, text = args
        if not (
            isinstance(configuration, Node)
            and configuration.kind == "CONST"
            and configuration.get("consttype") == REGCONFIG_TYPE
            and not configuration.get("constisnull")
        ):
            raise PolicyRefusal(
                "search", "the configuration is not a non-NULL regconfig constant"
            )
        value = _datum_oid(configuration.get("constvalue"))
        expected = self.catalogue.search_configuration()
        if expected is None or value != expected:
            raise PolicyRefusal(
                "search", f"configuration {value}, not {'.'.join(SEARCH_CONFIGURATION)}"
            )
        if not (
            isinstance(text, Node)
            and text.kind == "PARAM"
            and text.get("paramtype") == TEXT_TYPE
        ):
            found = text.kind if isinstance(text, Node) else repr(text)
            raise PolicyRefusal("search", f"the text is {found}, not a text parameter")
        collation = node.get("inputcollid")
        if collation != self.catalogue.default_collation():
            raise PolicyRefusal("collation", f"{signature}: collation {collation}")
        self._search_configs.add(id(configuration))

    def _match(self, node: Node) -> None:
        """Design note 4, decision 4: ``@@`` as ts_match_vq, a top-level
        conjunct of the statement's own WHERE, whose left operand is the
        search table's vector column and whose right operand is a
        websearch_to_tsquery call (``_search`` checks its arguments). The
        two operands are admitted here; anything else of a vector or a
        query stays refused."""
        query = self._queries[-1] if self._queries else None
        tree = query.get("jointree") if query is not None else None
        quals = tree.get("quals") if tree is not None else None
        conjuncts = (
            quals.get("args") or []
            if isinstance(quals, Node)
            and quals.kind == "BOOLEXPR"
            and quals.get("boolop") == "and"
            else [quals]
        )
        if len(self._queries) != 1 or not any(c is node for c in conjuncts):
            raise PolicyRefusal(
                "search", f"{VECTOR_MATCH} outside a top-level conjunct of WHERE"
            )
        args = node.get("args") or []
        vector, matched = args if len(args) == 2 else (None, None)
        if not (isinstance(vector, Node) and self._search_column(vector)):
            raise PolicyRefusal(
                "search", f"{VECTOR_MATCH}: the left operand is not {SEARCH_COLUMN}"
            )
        if not (
            isinstance(matched, Node)
            and matched.kind == "FUNCEXPR"
            and self.catalogue.routine(matched.get("funcid")).signature
            == WEBSEARCH_TO_TSQUERY
        ):
            raise PolicyRefusal(
                "search",
                f"{VECTOR_MATCH}: the right operand is not {WEBSEARCH_TO_TSQUERY}",
            )
        self._search_vars.add(id(vector))
        self._search_calls.add(id(matched))

    def _search_column(self, node: Node) -> bool:
        """Whether ``node`` reads the search table's vector column, by
        relation OID and column number, in the query being walked."""
        query = self._queries[-1] if self._queries else None
        return (
            node.kind == "VAR"
            and node.get("varlevelsup") == 0
            and query is not None
            and self._entry(query, node.get("varno")).get("rtekind") == RTE_RELATION
            and (
                self._entry(query, node.get("varno")).get("relid"),
                node.get("varattno"),
            )
            == self.catalogue.search_column()
        )

    def _equal(self, node: Node) -> None:
        """PR 5.5c: ``=`` as tsvector_eq, the sole target of a top-level
        SELECT whose left operand is the search table's vector column and
        whose right operand is a to_tsvector call (``_search`` checks its
        arguments), and only in E's own shape (``VECTOR_TEST_SHAPES``): the
        verifier's comparison, which returns a boolean and no vector.
        Anything else of two vectors stays refused."""
        query = self._queries[-1] if self._queries else None
        targets = (query.get("targetList") or []) if query is not None else []
        if not (
            query is not None
            and len(self._queries) == 1
            and COMMAND_TYPES.get(query.get("commandType")) == "select"
            and len(targets) == 1
            and targets[0].get("expr") is node
            and not targets[0].get("resjunk")
        ):
            raise PolicyRefusal(
                "search", f"{VECTOR_EQUAL} outside a SELECT of it alone"
            )
        args = node.get("args") or []
        vector, built = args if len(args) == 2 else (None, None)
        if not (isinstance(vector, Node) and self._search_column(vector)):
            raise PolicyRefusal(
                "search", f"{VECTOR_EQUAL}: the left operand is not {SEARCH_COLUMN}"
            )
        if not (
            isinstance(built, Node)
            and built.kind == "FUNCEXPR"
            and self.catalogue.routine(built.get("funcid")).signature == TO_TSVECTOR
        ):
            raise PolicyRefusal(
                "search", f"{VECTOR_EQUAL}: the right operand is not {TO_TSVECTOR}"
            )
        if self.shape_key not in VECTOR_TEST_SHAPES:
            raise PolicyRefusal(
                "search", f"{VECTOR_EQUAL} outside the verifier's comparison"
            )
        self._search_vars.add(id(vector))
        self._search_calls.add(id(built))

    def _compute_only(self, node: Node, signature: str) -> None:
        """C's statement: a top-level SELECT whose one target is this call,
        reading no relation, with no WHERE, HAVING, grouping, sort, DISTINCT,
        LIMIT or set operation, so that it gives exactly one row."""
        query = self._queries[-1] if self._queries else None
        targets = (query.get("targetList") or []) if query is not None else []
        tree = query.get("jointree") if query is not None else None
        if not (
            query is not None
            and len(self._queries) == 1
            and COMMAND_TYPES.get(query.get("commandType")) == "select"
            and not query.get("rtable")
            and tree is not None
            and tree.get("fromlist") is None
            and tree.get("quals") is None
            and len(targets) == 1
            and targets[0].get("expr") is node
            and not targets[0].get("resjunk")
            and all(
                query.get(name) is None
                for name in (
                    "setOperations",
                    "havingQual",
                    "groupClause",
                    "sortClause",
                    "distinctClause",
                    "limitCount",
                    "limitOffset",
                )
            )
        ):
            raise PolicyRefusal(
                "search", f"{signature} outside a table-free SELECT of it alone"
            )

    def _aggref(self, node: Node) -> None:
        oid = node.get("aggfnoid")
        self.called(oid, "aggregate")
        functions, sortop = self.catalogue.aggregate(oid)
        for function in functions:
            self.support(function, "aggregate")
        if sortop:
            self.support(self.catalogue.operator(sortop)[0], "aggregate sort operator")
            self.families(sortop, "aggregate sort operator")
        self.type_(node.get("aggtype"), "aggregate result")
        types = node.get("aggargtypes")
        for type_ in types.values if isinstance(types, Ids) else []:
            self.type_(type_, "aggregate argument")
        if any(
            type_ == TEXT_TYPE
            for type_ in (types.values if isinstance(types, Ids) else [])
        ):
            self.collation(node.get("inputcollid"), node.kind)

    def _coalesceexpr(self, node: Node) -> None:
        self.type_(node.get("coalescetype"), "COALESCE result")

    def _sublink(self, node: Node) -> None:
        if node.get("subLinkType") not in SUBLINK_TYPES:
            raise PolicyRefusal("sublink", str(node.get("subLinkType")))

    def _sortgroupclause(self, node: Node) -> None:
        pass  # read with its query, which holds the key's target entry

    def _setoperationstmt(self, node: Node) -> None:
        pass  # read with its query, which holds the arms

    def _onconflictexpr(self, node: Node) -> None:
        pass  # read with its query, which holds the excluded entry


def _datum_oid(value: Any) -> int | None:
    """An OID constant's value, read from the datum the server prints for
    it: its first four bytes, in the pinned platform's byte order
    (little-endian, x86-64). None when the datum is not four bytes long.
    Its input is the server's own datum on that platform; it is not a
    validator of other forms."""
    if not isinstance(value, Datum) or value.length != 4 or len(value.data) < 4:
        return None
    return int.from_bytes(bytes(b & 0xFF for b in value.data[:4]), "little")


def _nodes(value: Any, kind: str) -> Iterator[Node]:
    if isinstance(value, Node):
        if value.kind == kind:
            yield value
        for _, child in value.fields:
            yield from _nodes(child, kind)
    elif isinstance(value, list):
        for item in value:
            yield from _nodes(item, kind)


_RESULT_TYPE_FIELDS = {
    "VAR": "vartype",
    "PARAM": "paramtype",
    "CONST": "consttype",
    "OPEXPR": "opresulttype",
    "FUNCEXPR": "funcresulttype",
    "AGGREF": "aggtype",
    "COALESCEEXPR": "coalescetype",
    "ARRAYEXPR": "array_typeid",
}
_COLLATION_FIELDS = {
    "VAR": "varcollid",
    "PARAM": "paramcollid",
    "CONST": "constcollid",
    "OPEXPR": "opcollid",
    "FUNCEXPR": "funccollid",
    "AGGREF": "aggcollid",
}
_BOOLEAN_KINDS = frozenset({"BOOLEXPR", "SCALARARRAYOPEXPR", "SUBLINK", "NULLTEST"})


def _result_type(expr: Any) -> int:
    if isinstance(expr, Node):
        if expr.kind == "SUBLINK" and expr.get("subLinkType") == 4:
            targets = [
                t
                for t in expr.get("subselect").get("targetList")
                if not t.get("resjunk")
            ]
            return _result_type(targets[0].get("expr")) if targets else -1
        if expr.kind in _BOOLEAN_KINDS:
            return 16
        name = _RESULT_TYPE_FIELDS.get(expr.kind)
        if name is not None:
            return int(expr.get(name))
    return -1


def _collation(expr: Any) -> int:
    if isinstance(expr, Node) and expr.kind in _COLLATION_FIELDS:
        return int(expr.get(_COLLATION_FIELDS[expr.kind]))
    return -1


# --- Resolution ----------------------------------------------------------------


def _manifest() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(
        (SRC / "cairn" / "catalogue" / "pg" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    return loaded


def shape_key(shape: Shape) -> str:
    """A shape as one string, for the exception lists and for sorting."""
    return json.dumps(list(shape.segments), ensure_ascii=False)


# Refuse the retired octet expression even in a static declaration.
_BLOB_CAST = re.compile(r"\bCAST\s*\([^()]+\s+AS\s+BLOB\s*\)", re.IGNORECASE)


# The settings the scanner assumes, pinned for the resolver's transaction
# and read back before any candidate SQL (``sql_scan`` reads literals with
# ``standard_conforming_strings`` on). Templates, as the store's path is:
# pgvector's schema, quoted by the server, fills the braces.
SESSION_PINS = (
    ("search_path", SEARCH_PATH),
    ("standard_conforming_strings", "on"),
)


def pin_session(connection: Any, extension: str) -> None:
    """Sets each of ``SESSION_PINS``, filled with ``extension`` (pgvector's
    schema as ``quote_ident`` gives it), for the current transaction, then
    reads each back and refuses, by the setting's name, any difference."""
    pins = [(name, value.format(extension)) for name, value in SESSION_PINS]
    for name, value in pins:
        connection.execute(f"SET LOCAL {name} = {value}")
    for name, value in pins:
        (found,) = connection.execute(f"SHOW {name}").fetchone()
        if found != value:
            raise PolicyRefusal(name, str(found))


class Resolver:
    """One rolled-back transaction on a clone of the template, as the
    bootstrap superuser, under the store's search path, with a scratch
    schema for the functions whose bodies are read."""

    def __init__(self, connection: Any, policy: Policy | None = None) -> None:
        self.connection = connection
        self.policy = policy or default_policy()
        self._counter = 0
        self._prepared: str | None = None
        version = int(connection.execute("SHOW server_version_num").fetchone()[0])
        if version != PINNED_SERVER_VERSION_NUM:
            raise PolicyRefusal("server_version", str(version))
        from cairn.catalogue.pg_definition import definition_digest

        if definition_digest(connection) != _manifest()["definition_digest"]:
            raise PolicyRefusal("definition_digest")
        # Where pgvector is, under the store's own rules (decision 5).
        extension = sound_extension(
            connection.execute(
                EXTENSION_STATE, {"app": _manifest()["roles"]["app"]}
            ).fetchall()
        )
        if extension is None:
            raise PolicyRefusal("extension")
        pin_session(connection, extension.quoted)
        # EXPLAIN EXECUTE then plans each prepared candidate without
        # reading its parameters' values.
        connection.execute("SET LOCAL plan_cache_mode = force_generic_plan")
        self.scratch = f"scratch_{os.getpid()}"
        connection.execute(f"CREATE SCHEMA {self.scratch}")
        self.catalogue = Catalogue(connection)

    def _attempt(self, sql: str, parameters: Any = None) -> Any:
        """``sql`` through the extended query protocol (a prepared
        statement), which the server refuses, 42601, for more than one
        command, inside a savepoint."""
        import psycopg

        self.connection.execute("SAVEPOINT shape")
        try:
            cursor = self.connection.execute(sql, parameters, prepare=True)
            result = cursor.fetchall() if cursor.description is not None else []
        except psycopg.Error as error:
            self.connection.execute("ROLLBACK TO SAVEPOINT shape")
            raise PolicyRefusal(
                "server", f"{error.sqlstate}: {error.diag.message_primary}"
            ) from error
        self.connection.execute("RELEASE SAVEPOINT shape")
        return result

    def body(self, numbered: str) -> tuple[list[int], Any]:
        """The inferred parameter types and the stored body, for a text with
        $n placeholders, prepared as ``p<n>`` for ``plan``. Neither step
        plans the text."""
        self._counter += 1
        name = f"p{self._counter}"
        self._attempt(f"PREPARE {name} AS {numbered}")
        self._prepared = name
        (types,) = self._attempt(
            "SELECT parameter_types::oid[]::bigint[] FROM pg_catalog.pg_prepared_statements "
            "WHERE name = %s",
            (name,),
        )[0]
        names = []
        for oid in types:
            if oid not in PARAMETER_TYPES:
                raise PolicyRefusal("parameter_type", str(oid))
            names.append(PARAMETER_TYPES[oid])
        function = f"{self.scratch}.f{self._counter}"
        self._attempt(
            f"CREATE FUNCTION {function}({', '.join(names)}) RETURNS void "
            f"LANGUAGE sql BEGIN ATOMIC {numbered}; END"
        )
        ((text,),) = self._attempt(
            "SELECT prosqlbody::text FROM pg_catalog.pg_proc WHERE oid = %s::regproc",
            (function,),
        )
        return [int(t) for t in types], parse_node_tree(text)

    def plan(self, count: int) -> Any:
        """The generic plan of the statement ``body`` last prepared. Only
        after its body has passed the policy: planning folds constants, so
        it runs functions."""
        name = f"p{self._counter}"
        arguments = "" if not count else "(" + ", ".join(["NULL"] * count) + ")"
        ((plan,),) = self._attempt(
            f"EXPLAIN (VERBOSE, FORMAT JSON) EXECUTE {name}{arguments}"
        )
        return plan

    def deallocate(self) -> None:
        """Drops the statement ``body`` prepared, if any. A prepared
        statement belongs to the session and outlives the rollback, so
        ``resolve`` calls this on every exit after a PREPARE, once the
        variant's savepoint is rolled back. psycopg answers a ROLLBACK
        command, once it holds prepared statements of its own, with
        DEALLOCATE ALL, so the statement may already be gone: it is dropped
        if the server still lists it, and the name is cleared only after
        that succeeded."""
        if self._prepared is not None:
            (listed,) = self.connection.execute(
                "SELECT count(*) FROM pg_catalog.pg_prepared_statements "
                "WHERE from_sql AND name = %s",
                (self._prepared,),
            ).fetchone()
            if listed:
                self.connection.execute(f"DEALLOCATE {self._prepared}")
            self._prepared = None

    @staticmethod
    def variants(lists: int) -> list[tuple[int, ...]]:
        """The list lengths a shape with ``lists`` lists is resolved at: all
        at 1, all at 2, and for each list that list at 1 and at 3 with the
        others at 2. This rests on one claim: the server's treatment of one
        IN list does not depend on another list's length, which the mixed
        forms test for each list singly."""
        if lists == 0:
            return [()]
        found = [(1,) * lists, (2,) * lists]
        for index in range(lists):
            for length in (1, 3):
                lengths = (2,) * index + (length,) + (2,) * (lists - index - 1)
                if lengths not in found:
                    found.append(lengths)
        return found

    def resolve(
        self,
        shape: Shape,
        *,
        mutate: Any = None,
        mutate_at: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """The registry entry for ``shape``, without its sites, or a
        ``PolicyRefusal``. Test seams: ``mutate`` replaces each stored body
        before the policy reads it, or only the body at the list lengths
        ``mutate_at`` when that is given."""
        key = shape_key(shape)
        n = shape.lists
        variants = self.variants(n)
        rendered = {lengths: shape.render(lengths) for lengths in variants}
        # Nothing is sent for a text the scanner refuses, or reads as
        # another shape: a ';' in code above all, since the server would
        # read a second command.
        for lengths, text in rendered.items():
            try:
                read = normalise(text)
            except SqlScanError as error:
                raise PolicyRefusal("scan", str(error)) from error
            if read != (shape, lengths):
                raise PolicyRefusal("scan", "the text reads as another shape")
        fixed = sum(placeholder_count(s) for s in shape.segments)
        if fixed + 3 * shape.lists > MAX_FUNCTION_ARGUMENTS:
            raise PolicyRefusal("argument_bound", str(fixed + 3 * shape.lists))
        merged = Facts()
        found: dict[tuple[int, ...], tuple[list[int], Any]] = {}
        for lengths in variants:
            numbered, count = to_numbered(rendered[lengths])
            # One cleanup boundary per variant: its fallible work (PREPARE,
            # the scratch function, catalogue lookups, the policy walk, the
            # plan) runs inside one savepoint, rolled back and released on
            # every exit, so that the DEALLOCATE runs in a sound transaction
            # and the original exception propagates unchanged.
            self.connection.execute("SAVEPOINT variant")
            try:
                types, tree = self.body(numbered)
                if mutate is not None and mutate_at in (None, lengths):
                    tree = mutate(tree)
                walker = Walker(self.catalogue, self.policy, key)
                facts = walker.body(tree)
                # The relation and index guards, which the planner depends on
                # (it reads and folds index expressions and predicates): after
                # the body's own rules, so that a refusal names the rule that
                # applies, and before anything is planned.
                relation_guards(self.connection, facts.relations, self.catalogue)
                # Every index of every relation read or written: its operator
                # classes' support procedures, at the class's input type.
                for qualified in sorted(facts.relations):
                    for family, intype, method in self.catalogue.table_opclasses(
                        qualified
                    ):
                        for proc in self.catalogue.family_procedures(
                            family, intype, intype
                        ):
                            walker.support(proc, f"{method} index of {qualified}")
                # The cross-check that does not read the body.
                planned = _plan_relations(self.plan(count))
                if not planned <= facts.relations:
                    raise PolicyRefusal(
                        "explain", ", ".join(sorted(planned - facts.relations))
                    )
                if merged.command and facts.command != merged.command:
                    raise PolicyRefusal("command_type", "differs between lengths")
                merged.command = facts.command
                for name in ("reads", "called", "support", "kinds", "relations"):
                    getattr(merged, name).update(getattr(facts, name))
                for table, actions in facts.writes.items():
                    for action, columns in actions.items():
                        merged.writes.setdefault(table, {}).setdefault(
                            action, set()
                        ).update(columns)
                found[lengths] = (types, tree)
            finally:
                self.connection.execute("ROLLBACK TO SAVEPOINT variant")
                self.connection.execute("RELEASE SAVEPOINT variant")
                self.deallocate()
        parameters = _parameters(shape, found)
        for index in range(n):
            longer = (2,) * index + (3,) + (2,) * (n - index - 1)
            extra = sum(placeholder_count(s) for s in shape.segments[: index + 1])
            extra += 2 * index + 3
            if _drop_parameter(found[longer][1], extra) != found[(2,) * n][1]:
                raise PolicyRefusal("length_induction", f"list {index + 1}")
        entry: dict[str, Any] = {
            "text": list(shape.segments),
            "verb": merged.command,
            "parameters": parameters,
            "reads": sorted(merged.reads),
            "writes": {
                table: {
                    action: sorted(columns)
                    for action, columns in sorted(actions.items())
                }
                for table, actions in sorted(merged.writes.items())
            },
            "functions": sorted(merged.called),
            "support": sorted(merged.support),
            "node_kinds": sorted(merged.kinds),
        }
        for label, exceptions in (
            ("assignment_exception", self.policy.assignment_exceptions),
            ("collation_exception", self.policy.collation_exceptions),
        ):
            if key in exceptions:
                entry[label] = exceptions[key]
        return entry


def _plan_relations(plan: Any) -> set[str]:
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "Function Name" in node or "CTE Name" in node:
                raise PolicyRefusal("explain", "a function or CTE scan")
            if "Relation Name" in node:
                found.add(f"{node.get('Schema')}.{node['Relation Name']}")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(plan)
    return found


def _parameters(
    shape: Shape, found: dict[tuple[int, ...], tuple[list[int], Any]]
) -> list[dict[str, str]]:
    """The positional vector: each fixed parameter's type and each list's
    element type, the same at every length resolved."""
    result: list[dict[str, str]] | None = None
    for lengths, (types, _) in found.items():
        position = 0
        vector: list[dict[str, str]] = []
        for index, segment in enumerate(shape.segments):
            for _ in range(placeholder_count(segment)):
                vector.append({"type": PARAMETER_TYPES[types[position]]})
                position += 1
            if index < shape.lists:
                elements = {types[position + k] for k in range(lengths[index])}
                if len(elements) != 1:
                    raise PolicyRefusal("parameter_type", "an IN list of mixed types")
                vector.append({"list": PARAMETER_TYPES[elements.pop()]})
                position += lengths[index]
        if position != len(types):
            raise PolicyRefusal("parameter_type", "parameter count")
        if result is not None and vector != result:
            raise PolicyRefusal("parameter_type", "types differ between lengths")
        result = vector
    assert result is not None
    return result


def _drop_parameter(value: Any, paramid: int) -> Any:
    """``value`` with parameter ``paramid`` taken out of the IN list that
    holds it and every later parameter numbered one lower."""
    if isinstance(value, Node):
        if value.kind == "PARAM":
            number = value.get("paramid")
            if number > paramid:
                return Node(
                    "PARAM",
                    tuple(
                        (k, number - 1 if k == "paramid" else v)
                        for k, v in value.fields
                    ),
                )
            return value
        fields = []
        for name, child in value.fields:
            if (
                value.kind == "ARRAYEXPR"
                and name == "elements"
                and isinstance(child, list)
            ):
                child = [
                    e
                    for e in child
                    if not (
                        isinstance(e, Node)
                        and e.kind == "PARAM"
                        and e.get("paramid") == paramid
                    )
                ]
            fields.append((name, _drop_parameter(child, paramid)))
        return Node(value.kind, tuple(fields))
    if isinstance(value, list):
        return [_drop_parameter(item, paramid) for item in value]
    return value


# --- Effects -----------------------------------------------------------------

# The catalogues the effects section reads, its catalogue lookups
# (pg_collation for C, pg_language for a function's language) included.
# Each but pg_operator and pg_opclass is one the definition digest reads
# too (round 1 answer 3): the digest pins what those two give through the
# definition text of each index and constraint. A test records the queries
# as they run and holds both.
EFFECT_CATALOGUES = frozenset(
    {
        "pg_attrdef",
        "pg_attribute",
        "pg_class",
        "pg_collation",
        "pg_constraint",
        "pg_depend",
        "pg_index",
        "pg_inherits",
        "pg_language",
        "pg_am",
        "pg_opclass",
        "pg_namespace",
        "pg_operator",
        "pg_policy",
        "pg_proc",
        "pg_rewrite",
        "pg_trigger",
        "pg_type",
    }
)
# Foreign-key actions that write nowhere else: NO ACTION and RESTRICT.
QUIET_KEY_ACTIONS = frozenset({"a", "r"})
# The trigger event bits of pg_trigger.tgtype.
_TRIGGER_EVENTS = {"insert": 4, "delete": 8, "update": 16}

_EFFECT_QUERIES = {
    "table": (
        "SELECT c.oid::bigint, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r'"
    ),
    "triggers": (
        "SELECT t.tgname::text, t.tgtype::bigint, t.tgisinternal, "
        "t.tgfoid::bigint, t.tgqual IS NOT NULL, "
        "t.tgqual::text, t.tgenabled::text "
        "FROM pg_catalog.pg_trigger t WHERE t.tgrelid = %s ORDER BY 1"
    ),
    "identity": (
        "SELECT a.attname::text, a.attidentity::text, a.attgenerated::text, "
        "seq.relname::text, seqn.nspname::text "
        "FROM pg_catalog.pg_attribute a "
        "LEFT JOIN pg_catalog.pg_depend d ON d.refobjid = a.attrelid "
        "AND d.refobjsubid = a.attnum AND d.classid = 'pg_catalog.pg_class'::regclass "
        "AND d.refclassid = 'pg_catalog.pg_class'::regclass AND d.deptype = 'i' "
        "LEFT JOIN pg_catalog.pg_class seq ON seq.oid = d.objid AND seq.relkind = 'S' "
        "LEFT JOIN pg_catalog.pg_namespace seqn ON seqn.oid = seq.relnamespace "
        "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
        "AND (a.attidentity <> '' OR a.attgenerated <> '') ORDER BY a.attnum"
    ),
    "defaults": (
        "SELECT a.attname::text, d.adbin::text, a.attgenerated::text "
        "FROM pg_catalog.pg_attrdef d "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
        "WHERE d.adrelid = %s ORDER BY a.attnum"
    ),
    "domains": (
        "SELECT a.attname::text FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_type t ON t.oid = a.atttypid "
        "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
        "AND t.typtype <> 'b' ORDER BY a.attnum"
    ),
    "keys": (
        "SELECT k.conname::text FROM pg_catalog.pg_constraint k "
        "WHERE k.conrelid = %s AND k.contype = 'f' ORDER BY 1"
    ),
    "referencing": (
        "SELECT n.nspname::text || '.' || c.relname::text, k.conname::text, "
        "k.confupdtype::text, k.confdeltype::text "
        "FROM pg_catalog.pg_constraint k "
        "JOIN pg_catalog.pg_class c ON c.oid = k.conrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE k.confrelid = %s AND k.contype = 'f' ORDER BY 1, 2"
    ),
    "checks": (
        "SELECT k.conname::text, k.conbin::text FROM pg_catalog.pg_constraint k "
        "WHERE k.conrelid = %s AND k.contype = 'c' ORDER BY 1"
    ),
    "indexes": (
        "SELECT c.relname::text, i.indexprs::text, i.indpred::text "
        "FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
        "WHERE i.indrelid = %s ORDER BY 1"
    ),
    # Per key column; the GIN rule (decision 19(e)) reads the class's name,
    # the index's key and column counts, its indexed columns (0 for an
    # expression) and whether it has an expression or a predicate.
    "index_classes": (
        "SELECT c.relname::text, a.amname::text, oc.opcdefault, "
        "ocn.nspname::text, oc.opcintype::bigint, k.coll::bigint, "
        "oc.opcname::text, i.indnkeyatts::bigint, i.indnatts::bigint, "
        "i.indkey::int2[]::bigint[], "
        "i.indexprs IS NULL AND i.indpred IS NULL "
        "FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_catalog.pg_am a ON a.oid = c.relam "
        "CROSS JOIN LATERAL unnest(i.indclass::oid[], i.indcollation::oid[]) "
        "AS k(cls, coll) "
        "JOIN pg_catalog.pg_opclass oc ON oc.oid = k.cls "
        "JOIN pg_catalog.pg_namespace ocn ON ocn.oid = oc.opcnamespace "
        "WHERE i.indrelid = %s ORDER BY 1"
    ),
    "rules": (
        "SELECT r.rulename::text FROM pg_catalog.pg_rewrite r "
        "WHERE r.ev_class = %s ORDER BY 1"
    ),
    "policies": (
        "SELECT p.polname::text FROM pg_catalog.pg_policy p "
        "WHERE p.polrelid = %s ORDER BY 1"
    ),
    "inheritance": (
        "SELECT count(*) FROM pg_catalog.pg_inherits h "
        "WHERE h.inhrelid = %s OR h.inhparent = %s"
    ),
    "operator": "SELECT oprcode::oid::bigint FROM pg_catalog.pg_operator WHERE oid = %s",
}


def expression_functions(
    catalogue: Catalogue, text: str | None, context: str, what: str
) -> list[str]:
    """Every function a stored catalogue expression calls, directly or
    through an operator, by signature, after the walk of ``context``
    (``CONTEXT_KINDS``) has accounted for every node: a kind or field it
    does not admit is refused, under the ``effects`` rule, naming ``what``."""
    if not text:
        return []
    walker = Walker(catalogue, default_policy(), "", context)
    try:
        walker.value(parse_node_tree(text))
    except PolicyRefusal as refusal:
        raise PolicyRefusal("effects", f"{what}: {refusal}") from refusal
    return sorted({catalogue.routine(oid).signature for oid in walker.expression_calls})


def _allowed_expression_function(signature: str) -> bool:
    return signature.startswith(("pg_catalog.", "cairn."))


def _search_index(
    catalogue: Catalogue,
    oid: int,
    index: str,
    operator_class: tuple[str, str, bool, int],
    key: tuple[int, int, list[int], bool],
) -> None:
    """Decision 19(e): a GIN index only on the search table, by OID, with one
    plain key, its vector column, under pg_catalog's default tsvector_ops;
    no included column, expression or predicate. Each refusal names what
    differs."""
    found = catalogue.search_column()
    if found is None or found[0] != oid:
        raise PolicyRefusal("effects", f"index {index} is gin outside the search table")
    keys, columns, indexed, plain = key
    if (keys, columns) != (1, 1) or len(indexed) != 1:
        raise PolicyRefusal("effects", f"index {index}: gin of {columns} columns")
    if not plain:
        raise PolicyRefusal(
            "effects", f"index {index}: gin with an expression or a predicate"
        )
    if indexed != [found[1]]:
        raise PolicyRefusal(
            "effects", f"index {index}: gin of column {indexed[0]}, not {SEARCH_COLUMN}"
        )
    class_schema, class_name, default, intype = operator_class
    if (
        (class_schema, class_name) != SEARCH_OPERATOR_CLASS
        or not default
        or intype != TSVECTOR_TYPE
    ):
        raise PolicyRefusal(
            "effects", f"index {index} operator class {class_schema}.{class_name}"
        )


def relation_guards(
    connection: Any, relations: Iterable[str], catalogue: Catalogue | None = None
) -> dict[str, int]:
    """Each relation's OID, after refusing, by the ``effects`` rule, any
    relation that is not a table of a Cairn schema, or has row security, a
    rule, a policy or inheritance, or an index whose access method is not
    B-tree (or GIN, on the search table's vector alone: ``_search_index``),
    whose operator class is not the default built-in one of an
    admitted type, whose collation is neither none nor C, or whose
    expression or predicate holds a node kind its context does not admit
    (``expression_functions``) or calls a function outside ``pg_catalog``
    and ``cairn``. ``Resolver.resolve`` runs this before it plans a candidate,
    and ``effects`` for every relation read or written: one implementation
    of the rules."""
    catalogue = Catalogue(connection) if catalogue is None else catalogue
    allowed_collations = {0, catalogue.c_collation}

    def rows(name: str, *parameters: Any) -> list[tuple[Any, ...]]:
        return list(connection.execute(_EFFECT_QUERIES[name], parameters).fetchall())

    oids: dict[str, int] = {}
    for qualified in sorted(set(relations)):
        schema, table = qualified.split(".")
        found = rows("table", schema, table)
        if schema not in CAIRN_SCHEMAS or len(found) != 1:
            raise PolicyRefusal("effects", f"{qualified} is not a table")
        oid, row_security, forced = found[0]
        if row_security or forced:
            raise PolicyRefusal("effects", f"{qualified} has row security")
        if rows("rules", oid):
            raise PolicyRefusal("effects", f"{qualified} has a rule")
        if rows("policies", oid):
            raise PolicyRefusal("effects", f"{qualified} has a policy")
        if rows("inheritance", oid, oid)[0][0]:
            raise PolicyRefusal("effects", f"{qualified} has inheritance")
        for (
            index,
            method,
            default,
            class_schema,
            intype,
            collation,
            class_name,
            keys,
            columns,
            indexed,
            plain,
        ) in rows("index_classes", oid):
            if method == SEARCH_INDEX_METHOD:
                _search_index(
                    catalogue,
                    oid,
                    index,
                    (class_schema, class_name, default, intype),
                    (keys, columns, list(indexed), plain),
                )
                if collation != 0:
                    raise PolicyRefusal(
                        "effects", f"index {index} collation {collation}"
                    )
                continue
            if method != "btree":
                raise PolicyRefusal("effects", f"index {index} is {method}")
            if (
                not default
                or class_schema != "pg_catalog"
                or intype not in SCALAR_TYPES
            ):
                raise PolicyRefusal("effects", f"index {index} operator class")
            if collation not in allowed_collations:
                raise PolicyRefusal("effects", f"index {index} collation {collation}")
        for index, expressions, predicate in rows("indexes", oid):
            for function in sorted(
                set(
                    expression_functions(
                        catalogue, expressions, "index", f"index {index}"
                    )
                )
                | set(
                    expression_functions(
                        catalogue, predicate, "predicate", f"index {index} predicate"
                    )
                )
            ):
                if not _allowed_expression_function(function):
                    raise PolicyRefusal("effects", f"index {index}: {function}")
        oids[qualified] = oid
    return oids


def effects(
    connection: Any,
    writes: dict[str, set[str]],
    reads: Iterable[str] = (),
) -> dict[str, Any]:
    """The ``effects`` section: per written table and action, what the
    pinned definition makes the write do (addendum point 5, round 1
    answer 3). Every relation read or written first passes
    ``relation_guards``. Refuses, with ``PolicyRefusal``, anything outside
    what is permitted."""
    catalogue = Catalogue(connection)
    manifest_triggers = {(t["table"], t["name"]) for t in _manifest()["triggers"]}

    def rows(name: str, *parameters: Any) -> list[tuple[Any, ...]]:
        return list(connection.execute(_EFFECT_QUERIES[name], parameters).fetchall())

    oids = relation_guards(connection, set(writes) | set(reads), catalogue)
    section: dict[str, Any] = {}
    for qualified in sorted(writes):
        oid = oids[qualified]
        table = qualified.split(".")[1]
        if rows("domains", oid):
            raise PolicyRefusal("effects", f"{qualified} has a domain column")
        defaults = rows("defaults", oid)
        for column, _expression, generated in defaults:
            if not generated:
                raise PolicyRefusal("effects", f"{qualified}.{column} has a default")
        generated_columns = {
            column: expression_functions(
                catalogue, expression, "generated", f"{qualified}.{column}"
            )
            for column, expression, generated in defaults
            if generated
        }
        for column, functions in generated_columns.items():
            if not all(_allowed_expression_function(f) for f in functions):
                raise PolicyRefusal("effects", f"{qualified}.{column} generated")
        triggers = rows("triggers", oid)
        identity = [
            {"column": column, "kind": kind, "sequence": f"{seq_schema}.{sequence}"}
            for column, kind, _generated, sequence, seq_schema in rows("identity", oid)
            if kind
        ]
        for item in identity:
            if item["sequence"].split(".")[0] not in CAIRN_SCHEMAS:
                raise PolicyRefusal("effects", f"{qualified} identity sequence")
        checks = {
            name: expression_functions(catalogue, expression, "check", name)
            for name, expression in rows("checks", oid)
        }
        check_functions = sorted({f for fs in checks.values() for f in fs})
        index_functions = sorted(
            {
                f
                for index, expressions, predicate in rows("indexes", oid)
                for f in expression_functions(
                    catalogue, expressions, "index", f"index {index}"
                )
                + expression_functions(
                    catalogue, predicate, "predicate", f"index {index} predicate"
                )
            }
        )
        # Index functions were refused by relation_guards.
        for function in check_functions:
            if not _allowed_expression_function(function):
                raise PolicyRefusal("effects", f"{qualified}: {function}")
        keys = [name for (name,) in rows("keys", oid)]
        referencing = rows("referencing", oid)
        per_action: dict[str, Any] = {}
        for action in sorted(writes[qualified]):
            bit = _TRIGGER_EVENTS[action]
            user: list[dict[str, Any]] = []
            internal: list[str] = []
            for (
                name,
                tgtype,
                is_internal,
                function,
                has_when,
                qual,
                enabled,
            ) in triggers:
                if not tgtype & bit:
                    continue
                signature = catalogue.routine(function).signature
                if is_internal:
                    if not signature.startswith("pg_catalog.RI_FKey_"):
                        raise PolicyRefusal("effects", f"internal trigger {name}")
                    internal.append(signature)
                    continue
                if (table, name) not in manifest_triggers or not signature.startswith(
                    "cairn."
                ):
                    raise PolicyRefusal(
                        "effects", f"trigger {name} not in the manifest"
                    )
                when = (
                    expression_functions(catalogue, qual, "when", f"trigger {name}")
                    if has_when
                    else []
                )
                if not all(_allowed_expression_function(f) for f in when):
                    raise PolicyRefusal("effects", f"trigger {name} WHEN")
                user.append(
                    {
                        "name": name,
                        "function": signature,
                        "timing": "before" if tgtype & 2 else "after",
                        "level": "row" if tgtype & 1 else "statement",
                        "enabled": enabled,
                        "when_functions": when,
                    }
                )
            effect: dict[str, Any] = {
                "triggers": user,
                "key_triggers": sorted(set(internal)),
            }
            if action in ("insert", "update"):
                effect["keys_checked"] = keys
                effect["check_functions"] = check_functions
                effect["index_functions"] = index_functions
                effect["generated_columns"] = generated_columns
            if action == "insert":
                effect["identity"] = identity
            if action in ("update", "delete"):
                listed = []
                for source, name, on_update, on_delete in referencing:
                    taken = on_update if action == "update" else on_delete
                    if taken not in QUIET_KEY_ACTIONS:
                        raise PolicyRefusal("effects", f"{name} acts on {action}")
                    listed.append({"from": source, "key": name, "action": taken})
                effect["referencing_keys"] = listed
            per_action[action] = effect
        section[qualified] = per_action
    return section


# --- Generation ----------------------------------------------------------------


class CaptureError(ValueError):
    """A shape-log directory that cannot ground a generation or a check."""


def capture_entries(directory: Path) -> list[dict[str, Any]]:
    """The entries of a capture, refused when the directory is missing,
    holds no shape log, or records no producer-issued statement: any of
    them would yield only the enumerated families, silently."""
    directory = Path(directory)
    if not directory.is_dir():
        raise CaptureError(f"{directory} is not a directory")
    log = directory / PG_SHAPES_FILE
    if not log.is_file():
        raise CaptureError(f"{directory} holds no {PG_SHAPES_FILE} log")
    entries: list[dict[str, Any]] = json.loads(log.read_text(encoding="utf-8"))
    if not any(entry.get("producer") is not None for entry in entries):
        raise CaptureError(f"{directory} records no statement a producer issued")
    return entries


def captured(
    entries: list[dict[str, Any]], sites: Sites | None = None
) -> dict[Shape, set[str]]:
    """Each shape Cairn produced, with its producer sites, each
    recorded line resolved to its site. A line that holds no site call
    raises ``SiteUnresolved`` naming every such line."""
    sites = Sites() if sites is None else sites
    found: dict[Shape, set[str]] = {}
    unresolved: set[str] = set()
    for entry in entries:
        if entry["producer"] is None:
            continue
        try:
            site = sites.resolve(entry["producer"])
        except SiteUnresolved as error:
            unresolved.add(str(error))
            continue
        found.setdefault(Shape(tuple(entry["shape"])), set()).add(site)
    if unresolved:
        raise SiteUnresolved("; ".join(sorted(unresolved)))
    return found


def enumerated() -> dict[Shape, set[str]]:
    """Each shape of a member of a dynamic family, with its producer
    sites (``support.pg_families``)."""
    from support.pg_families import members

    found: dict[Shape, set[str]] = {}
    for text, site in members():
        found.setdefault(normalise(text)[0], set()).add(site)
    return found


class ListedSiteRefused(ValueError):
    """A declared PostgreSQL-only site that breaks the producer contract
    of design note 1b. The message names the site and the rule."""


_LISTED_METHODS = frozenset({"execute", "executemany", "query"})


def listed_path(site: str) -> str:
    """The module of a declared site, which must be spelled exactly as the
    capture and the statement log spell one: a repository-relative ``.py``
    path under ``src/cairn`` with no ``.`` or ``..`` part, outside the
    adapter and seam modules. Checked before anything is opened, so that an
    alias cannot reach an excluded module or escape the tree."""
    path = site.partition("::")[0]
    parts = path.split("/")
    if (
        parts[:2] != ["src", "cairn"]
        or path != PurePosixPath(path).as_posix()
        or any(part in ("", ".", "..") for part in parts)
        or not path.endswith(".py")
        or "\\" in path
    ):
        raise ListedSiteRefused(f"{site}: not a canonical path under src/cairn")
    if path.removeprefix("src/") in ADAPTER_MODULES | SEAM_MODULES:
        raise ListedSiteRefused(f"{site}: not a module above the seam")
    return path


def _listed_text(node: ast.expr | None) -> str | None:
    """A declared site's statement text: one string literal, or an f-string
    whose only interpolations are ``{placeholders}`` inside ``IN (...)``,
    each read as one ``?``. ``normalise`` folds a list of ``?`` into one
    shape, so the shape is the one every list length the site builds gives
    (the families test still requires the site to be listed with
    ``_SLOTS`` in ``support.pg_families.EXEMPT``). Anything else is None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if not isinstance(node, ast.JoinedStr):
        return None
    parts: list[str] = []
    for value in node.values:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            parts.append(value.value)
        elif (
            isinstance(value, ast.FormattedValue)
            and isinstance(value.value, ast.Name)
            and value.value.id == "placeholders"
            and value.conversion == -1
            and value.format_spec is None
            and parts
            and parts[-1].endswith("IN (")
        ):
            parts.append("?")
            parts.append("")
        else:
            return None
    # An f-string with no interpolation is not a literal: refused.
    return "".join(parts) if "?" in parts else None


def listed_statement(site: str, tree: ast.Module) -> Shape:
    """The shape of the one statement written at the declared ``site`` of
    ``tree``. Refused, never interpreted: anything but exactly one method
    call of that site name, in a function defined once, whose first
    positional argument is one string literal, in a module with no shared
    line (``refuse_crowded``, as for a recorded statement), resolving back
    to the site, and free of the retired octet expression.
    """

    def refuse(rule: str) -> ListedSiteRefused:
        return ListedSiteRefused(f"{site}: {rule}")

    path = listed_path(site)
    qualname = site.partition("::")[2].rpartition("#")[0]
    if (path, qualname) in FORWARDERS or (path, qualname) in NOT_SEAM_CALLS:
        raise refuse("a forwarder's or a known non-seam call")
    try:
        refuse_crowded(path, tree)
    except SiteUnresolved as crowded:
        # The line is named: it is in another function than the declared one.
        raise refuse(
            f"its module has a line two site calls share ({crowded})"
        ) from None
    # A function defined twice shares its site names with itself, and only
    # the last definition runs.
    definitions = [f for f in function_sites(tree) if f.qualname == qualname]
    if len(definitions) != 1:
        raise refuse(f"{len(definitions)} definitions of {qualname}")
    matches = [
        call
        for ordinal, call in enumerate(definitions[0].calls, 1)
        if site_name(path, qualname, ordinal) == site
    ]
    if len(matches) != 1:
        raise refuse("no call has this site name")
    (call,) = matches
    if not (isinstance(call.func, ast.Attribute) and call.func.attr in _LISTED_METHODS):
        raise refuse("not an execute, executemany or query method call")
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    ):
        raise refuse("arguments unpacked")
    first = call.args[0] if call.args else None
    text = _listed_text(first)
    if text is None:
        raise refuse("the first positional argument is not one string literal")
    line = reported_line(call)
    try:
        resolved = site_at(path, tree, line)
        shape = normalise(text)[0]
    except (SiteUnresolved, SqlScanError) as error:
        raise refuse(type(error).__name__) from None
    if resolved != site:
        raise refuse(f"its line resolves to {resolved}")
    if any(
        _BLOB_CAST.search(piece.text) for piece in pieces(text) if piece.kind == "code"
    ):
        raise refuse("CAST AS BLOB is not a PostgreSQL octet expression")
    return shape


def postgres_only(
    listed: Iterable[str] | None = None, root: Path = ROOT
) -> dict[Shape, set[str]]:
    """Each declared PostgreSQL-only shape with its declared sites
    (``POSTGRES_ONLY_SITES`` unless ``listed`` is given)."""
    trees: dict[str, ast.Module] = {}
    found: dict[Shape, set[str]] = {}
    for site in POSTGRES_ONLY_SITES if listed is None else listed:
        path = listed_path(site)
        if path not in trees:
            if not (root / path).is_file():
                raise ListedSiteRefused(f"{site}: no such module")
            source = (root / path).read_text(encoding="utf-8")
            trees[path] = ast.parse(source, path)
        found.setdefault(listed_statement(site, trees[path]), set()).add(site)
    return found


def generation_shapes(
    entries: list[dict[str, Any]],
    members: dict[Shape, set[str]] | None = None,
    sites: Sites | None = None,
    listed: dict[Shape, set[str]] | None = None,
) -> dict[Shape, set[str]]:
    """Collect native shapes from the capture, dynamic families and declarations.

    A captured call at a declared site must match its static SQL.
    """
    shapes = captured(entries, sites)
    listed = postgres_only() if listed is None else listed
    declarations = {site: shape for shape, found in listed.items() for site in found}
    for shape, found in shapes.items():
        for site in sorted(found & declarations.keys()):
            if shape != declarations[site]:
                raise ListedSiteRefused(
                    f"{site}: the capture attributes {shape_key(shape)} to it"
                )
    for source in (enumerated() if members is None else members, listed):
        for shape, found in source.items():
            shapes.setdefault(shape, set()).update(found)
    return shapes


def unregistered_listed(
    registry: StatementRegistry, listed: dict[Shape, set[str]]
) -> list[str]:
    """Each declared pair the registry does not hold as the store would find
    it: the production lookup of the declared shape's text gives no
    statement, another shape, or one without the site."""
    missing = []
    for shape, declared in sorted(listed.items(), key=lambda i: i[0].segments):
        found = registry.lookup(shape.render([1] * shape.lists))
        for site in sorted(declared):
            if found is None or found[0].shape != shape or site not in found[0].sites:
                missing.append(f"{site}: {json.dumps(list(shape.segments))}")
    return missing


def issued(entries: list[dict[str, Any]]) -> set[Shape]:
    """The shapes a producer issued: SQL only a test issued does not
    exercise an entry."""
    return {
        Shape(tuple(entry["shape"]))
        for entry in entries
        if entry["producer"] is not None
    }


def check_report(
    entries: list[dict[str, Any]],
    document: dict[str, Any],
    members: dict[Shape, set[str]] | None = None,
    sites: Sites | None = None,
    listed: dict[Shape, set[str]] | None = None,
) -> dict[str, Any]:
    """What ``check`` reports: the registered shapes no producer issued,
    split into family members (``by_enumeration``) and any other that is
    not declared PostgreSQL-only (``unissued``); every declared
    PostgreSQL-only shape with its declared sites, issued elsewhere or not
    (``postgres_only``); and every shape whose producer sites differ
    between the generation's inputs and the file, in both directions
    (``stale``)."""
    members = enumerated() if members is None else members
    listed = postgres_only() if listed is None else listed
    produced = issued(entries)
    registered = registered_shapes(document)
    unissued = [shape for shape in registered if shape not in produced]
    generated = generation_shapes(entries, members, sites, listed)
    return {
        "postgres_only": {
            json.dumps(list(shape.segments)): sorted(found)
            for shape, found in listed.items()
        },
        "by_enumeration": {
            json.dumps(list(shape.segments)): sorted(members[shape])
            for shape in unissued
            if shape in members
        },
        "unissued": sorted(
            json.dumps(list(shape.segments))
            for shape in unissued
            if shape not in members and shape not in listed
        ),
        "stale": sorted(
            json.dumps(list(shape.segments))
            for shape in set(generated) | set(registered)
            if generated.get(shape) != registered.get(shape)
        ),
    }


def read_statement_log(directory: Path) -> list[dict[str, Any]]:
    """The PostgreSQL store's log, written to the directory a test passes
    as ``PostgresStore(statement_log=...)``: one record per successful wire
    execution of a registered statement, from every process."""
    records: list[dict[str, Any]] = []
    for path in sorted(Path(directory).glob("pg-statements-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


def logged_site(frames: list[list[Any]], sites: Sites | None = None) -> str | None:
    """The producer site of a logged statement: the innermost recorded
    frame that is not a listed forwarder, resolved to its site; None when
    that frame is an adapter's, or every frame was a forwarder (the SQL was
    a test's own)."""
    for path, line, qualname in frames:
        if (path, qualname) in FORWARDERS:
            continue
        if path.removeprefix("src/") in ADAPTER_MODULES:
            return None
        return (Sites() if sites is None else sites).resolve(f"{path}:{line}")
    return None


def build_document(
    connection: Any,
    shapes: dict[Shape, set[str]],
    policy: Policy | None = None,
) -> tuple[dict[str, Any], dict[Shape, PolicyRefusal]]:
    """Resolve native PostgreSQL shapes and return the registry and refusals.
    Runs in one transaction, rolled back.
    """
    refused: dict[Shape, PolicyRefusal] = {}
    statements: list[dict[str, Any]] = []
    try:
        resolver = Resolver(connection, policy)
        for shape, sites in shapes.items():
            try:
                entry = resolver.resolve(shape)
            except PolicyRefusal as refusal:
                refused[shape] = refusal
                continue
            entry["sites"] = sorted(sites)
            statements.append(entry)
        writes: dict[str, set[str]] = {}
        reads: set[str] = set()
        for entry in statements:
            reads.update(entry["reads"])
            for table, actions in entry["writes"].items():
                writes.setdefault(table, set()).update(actions)
        section = effects(connection, writes, reads)
    finally:
        connection.rollback()
    statements.sort(key=lambda e: json.dumps(e["text"], ensure_ascii=False))
    document = {
        "format": REGISTRY_FORMAT,
        "server_version_num": PINNED_SERVER_VERSION_NUM,
        "definition_digest": _manifest()["definition_digest"],
        "statements": statements,
        "effects": section,
    }
    return document, refused


def extended_registry(
    connection: Any, texts: Iterable[str], site: str
) -> StatementRegistry:
    """The packaged registry with native PostgreSQL ``texts``, each resolved
    here under the same policy, for a test that sends its own statements through a
    PostgreSQL store (addendum point 8). A text the policy refuses raises
    ``PolicyRefusal``; one already registered is refused as a duplicate.
    ``connection`` is the bootstrap superuser's, on a clone of the template;
    the resolution is rolled back."""
    from cairn.catalogue.pg_statements import StatementRegistry, load_document

    packaged = load_document()
    shapes = {normalise(text)[0]: {site} for text in texts}
    document, refused = build_document(connection, shapes)
    if refused:
        raise next(iter(refused.values()))
    return StatementRegistry.from_document(
        {
            "format": packaged["format"],
            "statements": packaged["statements"] + document["statements"],
        }
    )


def dump(document: dict[str, Any]) -> str:
    """The file's bytes: sorted keys, one space of indent, a final newline."""
    return json.dumps(document, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def registered_shapes(document: dict[str, Any]) -> dict[Shape, set[str]]:
    """The file's shapes and producer sites, used by the freshness test."""
    return {
        Shape(tuple(entry["text"])): set(entry["sites"])
        for entry in document["statements"]
    }


# --- Capture from the PostgreSQL suite ----------------------------------------
#
# The PostgreSQL store's statement log (``read_statement_log``) records each
# registered statement a test run executed, its shape and the frames above
# the store; ``CAPTURE_MISSES_ENV`` adds, on the test side, each statement the
# store refused as unregistered (``support.catalogue_fixture``), so that a new
# statement is captured by the run that first fails on it. ``pg_capture``
# turns both into native shapes, which the generator combines with dynamic
# families and static declarations.
#
CAPTURE_MISSES_ENV = "CAIRN_TEST_PG_CAPTURE_MISSES"
PG_GENERATE_OPTION = "--sql-shapes-generate-pg"
OUTPUT_OPTION = "--sql-shapes-output"
REPORT_OPTION = "--sql-shapes-removals-report"
PG_SHAPES_FILE = "shapes-postgres.json"


def logged_producer(frames: list[list[Any]]) -> str | None:
    """``logged_site``'s producer as ``path:line``, which ``captured``
    resolves to its site; None for an adapter's or a test's own SQL."""
    for path, line, qualname in frames:
        if (path, qualname) in FORWARDERS:
            continue
        if path.removeprefix("src/") in ADAPTER_MODULES:
            return None
        return f"{path}:{line}"
    return None


def read_misses(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(Path(directory).glob("pg-misses-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


def pg_capture(log: Path, capture: Path) -> int:
    """Writes the capture of the PostgreSQL run whose statement log (and
    misses) are under ``log`` into ``capture``; returns how many records it
    read. Refused when the log holds nothing a producer issued."""
    records = [
        record
        for path in sorted({p.parent for p in Path(log).rglob("pg-*.jsonl")})
        for record in read_statement_log(path) + read_misses(path)
    ]
    entries = [
        {
            "method": record["method"],
            "shape": record["shape"],
            "producer": logged_producer(record["frames"]),
        }
        for record in records
    ]
    if not any(entry["producer"] is not None for entry in entries):
        raise CaptureError(f"{log} records no statement a producer issued")
    unique = {json.dumps(entry, sort_keys=True) for entry in entries}
    Path(capture).mkdir(parents=True, exist_ok=True)
    (Path(capture) / PG_SHAPES_FILE).write_text(
        json.dumps([json.loads(text) for text in sorted(unique)], indent=1) + "\n",
        encoding="utf-8",
    )
    return len(records)


def generate_postgres(connection: Any, capture: Path) -> dict[str, Any]:
    """The registry the PostgreSQL capture in ``capture`` gives; refused
    shapes fail."""
    entries = capture_entries(capture)
    document, refused = build_document(connection, generation_shapes(entries))
    if refused:
        raise AssertionError(
            {
                json.dumps(list(s.segments)): f"{r.rule}: {r.detail}"
                for s, r in refused.items()
            }
        )
    return document


ACCEPT_REMOVALS_FLAG = "--accept-removals"
ACCEPT_REMOVALS_OPTION = "--sql-shapes-accept-removals"


class RemovalsRefused(AssertionError):
    """A generated registry would remove shapes or producer sites from the
    packaged one, and the removals were not accepted."""


def removals(packaged: dict[str, Any], generated: dict[str, Any]) -> dict[str, Any]:
    """What ``generated`` removes from ``packaged``: each shape it no longer
    holds, with its sites, and each site a kept shape loses, by shape id
    (``shape_key``'s SHA-256, 12 hex digits, as ``pg_inventory`` names
    shapes). A capture that missed tests shows here, not silently."""

    def by_key(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {
            hashlib.sha256(shape_key(Shape(tuple(entry["text"]))).encode()).hexdigest()[
                :12
            ]: entry
            for entry in document["statements"]
        }

    old, new = by_key(packaged), by_key(generated)
    return {
        "shapes": {
            key: sorted(old[key]["sites"]) for key in sorted(set(old) - set(new))
        },
        "sites": {
            key: sorted(set(old[key]["sites"]) - set(new[key]["sites"]))
            for key in sorted(set(old) & set(new))
            if set(old[key]["sites"]) - set(new[key]["sites"])
        },
    }


def removals_text(found: dict[str, Any]) -> str:
    return (
        f"generate-pg removes {len(found['shapes'])} shapes and sites of "
        f"{len(found['sites'])} kept shapes from the packaged registry:\n"
        + json.dumps(found, indent=1)
    )


def checked_removals(
    packaged: dict[str, Any],
    generated: dict[str, Any],
    accept: bool,
    report: Path | None = None,
) -> dict[str, Any]:
    """``removals``, written to ``report`` when given (accepted or not): a
    file in a temporary directory ``main_postgres`` made and hands over by
    ``REPORT_OPTION``, so that it can show the report after pytest's
    capture; refused unless ``accept``."""
    found = removals(packaged, generated)
    if report is not None:
        Path(report).write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
    if found["shapes"] or found["sites"]:
        if not accept:
            raise RemovalsRefused(
                f"removals not accepted: rerun with {ACCEPT_REMOVALS_FLAG} "
                "once each is meant"
            )
    return found


# --- Command line -----------------------------------------------------------


def add_generator_options(group: pytest.OptionGroup) -> None:
    group.addoption(
        CHECK_OPTION,
        metavar="DIR",
        default=None,
        help="list registered shapes no test in the shape logs in DIR issued",
    )
    group.addoption(
        PG_GENERATE_OPTION,
        metavar="DIR",
        default=None,
        help="generate a registry from the PostgreSQL capture in DIR (pg_capture)",
    )
    group.addoption(
        ACCEPT_REMOVALS_OPTION,
        action="store_true",
        default=False,
        help="let the PostgreSQL generation remove packaged shapes or sites",
    )
    group.addoption(
        REPORT_OPTION,
        metavar="FILE",
        default=None,
        help="where the PostgreSQL generation hands its removals report back",
    )
    group.addoption(
        OUTPUT_OPTION,
        metavar="FILE",
        default=None,
        help="where the PostgreSQL generation writes its registry",
    )


_GENERATOR_TEST = "tests/catalogue/test_pg_statement_generate.py::test_generate"


class _Outcome:
    """A pytest plugin that records the tests whose call passed."""

    def __init__(self) -> None:
        self.passed: set[str] = set()

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.when == "call" and report.passed:
            self.passed.add(report.nodeid)


def main(argv: list[str]) -> int:
    """Run the generator on a PostgreSQL statement log."""
    if argv[:1] == ["generate-pg"] and (
        len(argv) == 3 or len(argv) == 4 and argv[3] == ACCEPT_REMOVALS_FLAG
    ):
        return main_postgres(
            Path(argv[1]).resolve(), Path(argv[2]).resolve(), accept=len(argv) == 4
        )
    print(
        f"usage: generate-pg LOG_DIR OUTPUT [{ACCEPT_REMOVALS_FLAG}]", file=sys.stderr
    )
    return 2


def main_postgres(log: Path, output: Path, *, accept: bool = False) -> int:
    """``generate-pg LOG_DIR OUTPUT [--accept-removals]``: the registry from
    a PostgreSQL run, written to ``OUTPUT``, never to the packaged file
    unless named. Every shape and producer site it would remove from the
    packaged registry is reported, and nothing is written unless
    ``--accept-removals`` is given: a capture that missed tests cannot pass
    for a smaller registry silently. LOG_DIR
    is the ``CAIRN_TEST_PG_STATEMENT_LOG`` (and ``CAIRN_TEST_PG_CAPTURE_MISSES``)
    directory of a run such as::

        CAIRN_TEST_PG_STATEMENT_LOG=LOG_DIR CAIRN_TEST_PG_CAPTURE_MISSES=1 \\
            CAIRN_REQUIRE_POSTGRES=1 uv run --locked pytest -n 5 -q --no-cov \\
            -m postgres tests
    """
    import tempfile

    import pytest

    # Everything this command makes beside the registry it writes is in one
    # temporary directory, removed afterwards: it claims and deletes no file
    # next to OUTPUT.
    with tempfile.TemporaryDirectory() as work:
        capture = Path(work) / "capture"
        report = Path(work) / "removals.json"
        try:
            pg_capture(log, capture)
        except CaptureError as error:
            print(f"refused: {error}", file=sys.stderr)
            return 2
        os.chdir(ROOT)
        outcome = _Outcome()
        status = int(
            pytest.main(
                [
                    "--no-cov",
                    "-q",
                    "-p",
                    "no:randomly",
                    f"{PG_GENERATE_OPTION}={capture}",
                    f"{OUTPUT_OPTION}={output}",
                    f"{REPORT_OPTION}={report}",
                    *([ACCEPT_REMOVALS_OPTION] if accept else []),
                    _GENERATOR_TEST,
                ],
                plugins=[outcome],
            )
        )
        # Shown here, outside pytest's capture, whether the removals were
        # accepted (the run passed) or refused (it failed).
        if report.is_file():
            found = json.loads(report.read_text(encoding="utf-8"))
            if found["shapes"] or found["sites"]:
                print(removals_text(found))
                print(
                    "removals accepted"
                    if accept
                    else f"removals refused: rerun with {ACCEPT_REMOVALS_FLAG}"
                )
            else:
                print("generate-pg removes nothing from the packaged registry")
    if status == 0 and _GENERATOR_TEST not in outcome.passed:
        print(f"{_GENERATOR_TEST} did not run and pass", file=sys.stderr)
        return 1
    return status


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "tests"))
    raise SystemExit(main(sys.argv[1:]))
