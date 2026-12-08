"""Which tests of the both-backend files run on PostgreSQL, checked rather
than assumed (plan slice 3, PR D, Task D3 Steps 3 and 4).

A test inside a both-backend module that stays on SQLite carries one of the
markers of ``support.catalogue_fixture.STAYS_ON_SQLITE``, and the fixture
then deselects its PostgreSQL case. Which tests need one is decided from
what they do, by an AST pass over the module, following the module's own
helper functions transitively:

* it calls anything imported from ``cairn.operations.backup`` or
  ``cairn.operations.restore``: ``sqlite_only``;
* it opens or reads the catalogue file itself (``sqlite3``,
  ``CATALOGUE_FILENAME``, ``_open_write_connection``, the file name as a
  literal): ``sqlite_only``. Until PR E a write a store connection
  refuses was such a reason and carried ``tamper``; those tests now write
  through ``catalogue.tamper`` on both backends, the pass admits the
  marker for nothing and every module's ``tamper`` count is 0. Asking
  the fixture for a data path is not such a reason: on
  PostgreSQL the path names the fixture's store (``support.store``);
* it takes SQLite's lease (a name imported from ``cairn.runtime.lease``):
  ``sqlite_only``. A variable that merely has ``lease`` in its name is not
  such a reason. Injecting an unknown commit (``CommitAmbiguity``,
  ``StoreCommitUnknown``, a ``commit=`` keyword) was one until PR B of
  slice 4 resolved such commits on PostgreSQL too; it is none now;
* it composes a server or an owner on a SQLite catalogue of its own: it
  uses a name imported from ``memory_support``, whose instance is a SQLite
  one (its client ``Api`` and constant ``SCOPE`` excepted), or one of the
  bootstrap procedures by a configuration of the test's
  (``PROCEDURES`` of ``cairn.bootstrap.procedures``): ``sqlite_only``.
  Until PR D of slice 4 these carried ``slice_4``, for want of a server on
  PostgreSQL, and until PR 5.5c slice 5's own marker where what they
  needed there was the Attic; both markers are retired. A test that
  composes on the fixture's own catalogue
  does so through ``support.served`` and is none of these.

A helper named only in a test's decorators, as a ``parametrize`` value, is
followed like one it calls.

One kind of reason the pass cannot find: what another process reads. The
test that hands the catalogue's path to a subprocess, which runs the
SQLite entry point on the file, is listed in ``REVIEWED`` with its marker
and a digest of its exact source; a change to the test voids the entry.

A test with none of these carries no marker; one with any carries exactly
one that one of them admits. The collection check runs ``pytest
--collect-only`` once in a subprocess, which starts no container, with
``support.catalogue_fixture``'s plugin writing what pytest holds for each
case, collected or deselected: the value of its ``store_backend``
parameter, its marks, and which objects its other parameters hold. Nothing
is read from a case's id. Every test of a both-backend module that asks
for ``catalogue`` must be collected as often on PostgreSQL as on SQLite
for each combination of its other parameters, with none of its cases
deselected; a marked test is collected on SQLite only, and its PostgreSQL
cases, as many, are the deselected ones. Combinations are counted, since
two can hold the same objects; pytest generates the whole product, so one
can be missing on one backend only by being deselected, which is why the
deselected cases are read too. A case on PostgreSQL must carry
the ``postgres`` mark, which ``-m postgres`` and ``CAIRN_REQUIRE_POSTGRES``
select by, and no other case may. Tests that never ask for a catalogue
(pure codec tests, say) run once and are counted as ``none``. The counts
per module and reason must equal ``TABLE``.

**The authority, administration and conformance packages** (slice 4, PR
C), and two modules of ``tests/evidence`` (slice 5, PR 5.1c:
``CHECKED_PACKAGES``), are held instead to ``support/backend_inventory.txt``: every collected
test of the three, by repository-relative identity, with one expected
state. A second collection of those packages must hold exactly the
inventory's identities, a test whose every case is deselected included,
and each identity of the inventory must have a collected case; a
store-free or pending test asks for no catalogue and nothing of it is
deselected, and since C4 only PR D's may still be pending; a ``both`` or ``sends-nothing`` test is collected as often on
PostgreSQL as on SQLite per combination, as above, carries no marker, no
``skip``, ``skipif`` or ``xfail`` mark whatever its condition, and does
nothing the AST pass finds, and the pass must find it, as a function of
module level; an exception carries its marker alone and its PostgreSQL
cases are the deselected ones. That a converted case really reaches
PostgreSQL at run time, and that a store-free test opens no SQLite, is the
fixture's to check (``support.catalogue_fixture``, "The run-time check").
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from support.catalogue_fixture import (
    CHECKED_PACKAGES,
    COLLECTED_ENV,
    SENDS_NOTHING,
    STAYS_ON_SQLITE,
    identity,
    in_checked,
    load_inventory,
)

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent

# The modules the plan names for both backends (Task D3 Step 1).
PLANNED = frozenset(
    {
        "test_audit.py",
        "test_transactions.py",
        "test_verification.py",
        "test_proposal_verification.py",
        "test_session_verification.py",
        "test_extraction_cache.py",
        "test_utf8_text_columns.py",
        "test_proposal_conflicts.py",
    }
)

# Modules whose every test runs on PostgreSQL only, each appearing once,
# on postgres: what they prove cannot happen on SQLite (the two proposal
# conflicts need a second writer, which SQLite's write lock shuts out).
POSTGRES_ONLY = frozenset({"test_proposal_conflicts.py"})

# Per converted module: the tests, by function, that stay on SQLite, per
# reason, and the tests that ask for no catalogue at all.
TABLE: dict[str, dict[str, int]] = {
    "test_audit.py": {
        "tamper": 0,
        "sqlite_only": 0,
        "none": 35,
    },
    "test_extraction_cache.py": {
        "tamper": 0,
        "sqlite_only": 0,
        "none": 0,
    },
    "test_transactions.py": {
        "tamper": 0,
        "sqlite_only": 7,
        "none": 1,
    },
    "test_verification.py": {
        "tamper": 0,
        "sqlite_only": 13,
        "none": 2,
    },
    "test_session_verification.py": {
        "tamper": 0,
        "sqlite_only": 6,
        "none": 0,
    },
    "test_proposal_verification.py": {
        "tamper": 0,
        "sqlite_only": 3,
        "none": 0,
    },
    "test_utf8_text_columns.py": {
        "tamper": 0,
        "sqlite_only": 1,
        "none": 0,
    },
    "test_proposal_conflicts.py": {
        "tamper": 0,
        "sqlite_only": 0,
        "none": 0,
    },
}

# Planned modules not yet converted: none is left.
PENDING: frozenset[str] = frozenset()

BACKUP_MODULES = ("cairn.operations.backup", "cairn.operations.restore")
# The bootstrap procedures' module and the package that re-exports them. Of
# either, only the procedures compose: the exception and the result types
# are named by tests that run the procedures through ``support.served`` on
# the fixture's backend.
BOOTSTRAP_MODULES = ("cairn.bootstrap", "cairn.bootstrap.procedures")
PROCEDURES = frozenset({"bootstrap_realm", "recover_realm"})
LEASE_MODULES = ("cairn.runtime.lease",)
# The modules whose use keeps a test on SQLite as "composed".
GUARDED = ("memory_support", *LEASE_MODULES, *BOOTSTRAP_MODULES)
# What ``memory_support`` offers that composes nothing: its client, over an
# HTTP client the caller hands it, and its scope constant. A test that
# composes on the fixture's catalogue through ``support.served`` may use
# them; its ``Instance`` and ``serve``, and the module bound whole, compose.
MEMORY_CLIENT = frozenset({"Api", "SCOPE"})
FILE_NAMES = frozenset(
    {"sqlite3", "CATALOGUE_FILENAME", "_open_write_connection", "open_schema13"}
)
# What the pass cannot find, judged by a reviewer instead and pinned to the
# test's exact source: (module, test) -> (marker, digest, reason). An entry
# is in force only while the digest matches and the pass itself finds no
# reason; ``source_digest`` gives the digest.
REVIEWED: dict[tuple[str, str], tuple[str, str, str]] = {
    (
        "test_session_verification.py",
        "test_verifier_runs_without_loading_producer_or_transport",
    ): (
        "sqlite_only",
        "768759c6ae3773fb",
        "it starts another Python process that imports only the verifier and "
        "calls verify_catalogue(config) on the data path: the SQLite entry "
        "point, lease included, reading the catalogue file. The fixture's "
        "PostgreSQL store lives in this process and cannot be handed over; "
        "what a subprocess reads is not something the AST pass can decide.",
    ),
    (
        "test_verification.py",
        "test_custody_non_canonical_json_of_undecodable_octets_is_detected",
    ): (
        "sqlite_only",
        "72034eb6f031b009",
        "it writes the octet 0xff into scope_segments and metadata, which "
        "are text columns on both backends. SQLite stores any octets in a "
        "text column; PostgreSQL refuses text that is not valid UTF-8, for "
        "every role, so the attack cannot be made there. It writes through "
        "catalogue.tamper and opens no file, so the pass finds nothing.",
    ),
}
ADMITS = {
    "backup": frozenset({"sqlite_only"}),
    "file": frozenset({"sqlite_only"}),
    "composed": frozenset({"sqlite_only"}),
}


def _file(module: str) -> Path:
    """A module of this package by its name, any other by its
    repository-relative path."""
    return ROOT / module if "/" in module else HERE / module


def _tree(module: str) -> ast.Module:
    return ast.parse(_file(module).read_text(encoding="utf-8"))


def _imported_names(
    tree: ast.Module, modules: tuple[str, ...] = BACKUP_MODULES
) -> frozenset[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module in modules:
            names.update(alias.asname or alias.name for alias in node.names)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in modules:
                    names.add((alias.asname or alias.name).split(".")[0])
    return frozenset(names)


def _names_guarded(node: ast.Import | ast.ImportFrom) -> bool:
    """Whether an import statement names a guarded module, as the module
    imported, as the module imported from, or as a submodule taken from
    its package (``from cairn.bootstrap import procedures``)."""
    if isinstance(node, ast.Import):
        return any(alias.name in GUARDED for alias in node.names)
    return node.module in GUARDED or any(
        f"{node.module}.{alias.name}" in GUARDED for alias in node.names
    )


def _composed_names(tree: ast.Module) -> frozenset[str]:
    """The names a module binds that compose a server or an owner on a
    SQLite catalogue of the test's own, or take SQLite's lease.

    One form is read: a plain import statement at the top of the module.
    From it come everything imported from ``memory_support`` and the lease
    module; a bootstrap procedure under whatever name it is imported, from
    its module or from the package that re-exports it; and a bootstrap
    module or package bound whole, under whatever name, which is taken for
    a use of its procedures without looking at which attribute is read.

    Every other mention of a guarded module is refused, with a
    ``ValueError`` that fails the gate, not interpreted: an import of one
    anywhere below the top of the module (under a condition, in a ``try``,
    inside a function or a class), a star import, and any string that is
    exactly a guarded module's name, which is how an import by a call
    (``import_module``, ``__import__``, under any name and by position or
    keyword) names its module. A name computed at run time is beyond the
    pass: that takes deliberate construction."""
    top = {id(node) for node in tree.body}
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and _names_guarded(node):
            if id(node) not in top:
                raise ValueError(
                    f"line {node.lineno}: a guarded module imported below the "
                    "top of the module binds names the pass cannot see"
                )
            if isinstance(node, ast.Import):
                names.update(
                    alias.asname or alias.name.split(".")[0]
                    for alias in node.names
                    if alias.name in GUARDED
                )
                continue
            if any(alias.name == "*" for alias in node.names):
                raise ValueError(
                    f"line {node.lineno}: a star import of a guarded module "
                    "binds names the pass cannot see"
                )
            whole = node.module in ("memory_support", *LEASE_MODULES)
            spared = MEMORY_CLIENT if node.module == "memory_support" else frozenset()
            names.update(
                alias.asname or alias.name
                for alias in node.names
                if (whole and alias.name not in spared)
                or (node.module in BOOTSTRAP_MODULES and alias.name in PROCEDURES)
                or f"{node.module}.{alias.name}" in GUARDED
            )
        elif isinstance(node, ast.Constant) and node.value in GUARDED:
            raise ValueError(
                f"line {node.lineno}: a guarded module named in a string is "
                "an import the pass cannot see"
            )
    return frozenset(names)


def _backup_names(tree: ast.Module) -> frozenset[str]:
    return _imported_names(tree, BACKUP_MODULES)


def _own_triggers(
    node: ast.AST,
    backup: frozenset[str],
    composed: frozenset[str] = frozenset(),
) -> set[str]:
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            if child.id in backup:
                found.add("backup")
            if child.id in composed:
                found.add("composed")
            if child.id in FILE_NAMES:
                found.add("file")
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            if "catalogue.sqlite3" in child.value:
                found.add("file")
    return found


def _called(node: ast.AST) -> set[str]:
    return {
        child.func.id
        for child in ast.walk(node)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
    } | {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    }


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _markers(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    found: set[str] = set()
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (
            isinstance(target, ast.Attribute)
            and target.attr in STAYS_ON_SQLITE
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "mark"
        ):
            found.add(target.attr)
    return found


@cache
def triggers(module: str) -> dict[str, set[str]]:
    """Per test function, what it does that keeps it on SQLite, through the
    module's own helpers transitively."""
    return _triggers_of(_tree(module))


def _triggers_of(tree: ast.Module) -> dict[str, set[str]]:
    """``triggers`` for a module's syntax tree: the gate's decision."""
    backup = _backup_names(tree)
    composed = _composed_names(tree)
    functions = _functions(tree)
    own = {
        name: _own_triggers(node, backup, composed) for name, node in functions.items()
    }
    calls = {name: _called(node) & functions.keys() for name, node in functions.items()}
    result: dict[str, set[str]] = {}
    for name in functions:
        if not name.startswith("test_"):
            continue
        seen, pending, found = {name}, [name], set()
        while pending:
            current = pending.pop()
            found |= own[current]
            for callee in calls[current] - seen:
                seen.add(callee)
                pending.append(callee)
        result[name] = found
    return result


def source_digest(module: str, name: str) -> str:
    """The first 16 hex digits of the SHA-256 of a test function's exact
    source lines, its decorators included."""
    node = _functions(_tree(module))[name]
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    lines = _file(module).read_text(encoding="utf-8").splitlines(keepends=True)
    assert node.end_lineno is not None
    return hashlib.sha256(
        "".join(lines[first - 1 : node.end_lineno]).encode("utf-8")
    ).hexdigest()[:16]


def _reviewed(module: str, name: str, marked: set[str]) -> str | None:
    """None if the test is a reviewed entry, in force and marked as the
    entry says; otherwise what is wrong."""
    marker, digest, _reason = REVIEWED[module, name]
    now = source_digest(module, name)
    if now != digest:
        return (
            f"{module}::{name} is a reviewed entry whose source changed: "
            f"its digest is {now}, pinned {digest}; re-read the test, review "
            "the entry again and re-pin it"
        )
    if marked != {marker}:
        return f"{module}::{name} is reviewed as {marker}, marked {sorted(marked)}"
    return None


def _misplaced(module: str) -> list[str]:
    functions = _functions(_tree(module))
    problems: list[str] = []
    for name, found in triggers(module).items():
        marked = _markers(functions[name])
        if not found:
            if (module, name) in REVIEWED:
                problem = _reviewed(module, name, marked)
                if problem is not None:
                    problems.append(problem)
            elif marked:
                problems.append(f"{module}::{name} is marked {sorted(marked)}")
            continue
        if (module, name) in REVIEWED:
            problems.append(
                f"{module}::{name} needs no reviewed entry: {sorted(found)}"
            )
        admitted = (
            ADMITS["backup"]
            if "backup" in found
            else frozenset().union(*(ADMITS[t] for t in found))
        )
        if len(marked) != 1 or not marked <= admitted:
            problems.append(
                f"{module}::{name} does {sorted(found)}, marked {sorted(marked)}"
            )
    return problems


def test_every_planned_module_is_converted_or_listed_as_pending() -> None:
    assert TABLE.keys() | PENDING == PLANNED
    assert all((HERE / module).is_file() for module in PLANNED)


def test_a_test_stays_on_sqlite_exactly_when_what_it_does_requires_it() -> None:
    assert [p for module in sorted(TABLE) for p in _misplaced(module)] == []


def test_the_pass_finds_each_kind_of_trigger() -> None:
    source = """
from cairn.operations.backup import create_backup
import sqlite3

def _helper():
    return sqlite3.connect("x")

def test_backup():
    create_backup()

def test_file_through_a_helper():
    _helper()

def test_ambiguity(catalogue):
    CatalogueTransactions(commit=lambda c: None)

def test_plain(catalogue):
    catalogue.store("c")

def _boot(path):
    bootstrap_realm(path)

@pytest.mark.parametrize("call", [_boot])
def test_composed_through_a_parameter(catalogue, call):
    call(catalogue)
"""
    tree = ast.parse(
        "from cairn.bootstrap.procedures import bootstrap_realm\n" + source
    )
    backup = _backup_names(tree)
    composed = _composed_names(tree)
    functions = _functions(tree)
    assert composed == {"bootstrap_realm"}
    assert _own_triggers(functions["_boot"], backup, composed) == {"composed"}
    assert "_boot" in _called(functions["test_composed_through_a_parameter"])
    assert _own_triggers(functions["test_backup"], backup) == {"backup"}
    assert _own_triggers(functions["_helper"], backup) == {"file"}
    # An unknown commit injected runs on both backends (slice 4, PR B).
    assert _own_triggers(functions["test_ambiguity"], backup) == set()
    assert _own_triggers(functions["test_plain"], backup) == set()


_USES = """
def _helper(catalogue):
    return {name}(catalogue)

def test_direct(catalogue):
    {name}(catalogue)

def test_attribute(catalogue):
    {name}.x(catalogue)

def test_through_a_helper(catalogue):
    _helper(catalogue)

def test_plain(catalogue):
    catalogue.store("c")
"""


@pytest.mark.parametrize(
    ("imports", "names"),
    [
        ("from cairn.bootstrap.procedures import bootstrap_realm", {"bootstrap_realm"}),
        ("from cairn.bootstrap.procedures import bootstrap_realm as boot", {"boot"}),
        ("from cairn.bootstrap import recover_realm as again", {"again"}),
        ("import cairn.bootstrap.procedures as procedures", {"procedures"}),
        ("import cairn.bootstrap.procedures", {"cairn"}),
        ("import cairn.bootstrap as b", {"b"}),
        ("from cairn.bootstrap import procedures", {"procedures"}),
        ("from cairn.bootstrap import procedures as p", {"p"}),
        ("from cairn import bootstrap", {"bootstrap"}),
        ("from memory_support import Instance as I, serve", {"I", "serve"}),
        # Its client and its scope constant compose nothing.
        ("from memory_support import SCOPE, Api as A, serve", {"serve"}),
        ("import memory_support as m", {"m"}),
        ("from cairn.runtime.lease import DataDirectoryLease as L", {"L"}),
        # The exception and the results compose nothing.
        (
            "from cairn.bootstrap.procedures import BootstrapError, BootstrapResult",
            set(),
        ),
        ("from cairn.bootstrap import RecoveryResult as R", set()),
        ("from support import served", set()),
    ],
)
def test_a_plain_import_at_the_top_decides_the_tests_that_use_it(
    imports: str, names: set[str]
) -> None:
    """The gate's decision, test by test: a procedure renamed on import,
    reached through its module or taken from the package that re-exports
    it composes all the same, whether the test calls it, reads an attribute
    of it or reaches it through a helper of the module; a test that uses
    none of the names is left alone."""
    assert _composed_names(ast.parse(imports)) == names
    for name in names:
        decided = _triggers_of(ast.parse(imports + _USES.format(name=name)))
        assert decided == {
            "test_direct": {"composed"},
            "test_attribute": {"composed"},
            "test_through_a_helper": {"composed"},
            "test_plain": set(),
        }


@pytest.mark.parametrize(
    "source",
    [
        # Below the top of the module, whatever the statement.
        "import sys\nif sys.platform:\n"
        "    from cairn.bootstrap import recover_realm as recover\n",
        "try:\n    import cairn.bootstrap.procedures as p\n"
        "except ImportError:\n    p = None\n",
        "def test_it(catalogue):\n"
        "    from cairn.bootstrap.procedures import bootstrap_realm as boot\n"
        "    boot(catalogue)\n",
        "class Holder:\n    from memory_support import Instance\n\n"
        "def test_it(catalogue):\n    Holder.Instance(catalogue)\n",
        "with open('x'):\n    from cairn.runtime.lease import DataDirectoryLease\n",
        "def test_it(catalogue):\n    from cairn import bootstrap\n",
        "def test_it(catalogue):\n    from cairn.bootstrap import BootstrapError\n",
        # A star import.
        *(f"from {module} import *\n" for module in GUARDED),
        # By a call: positional, by keyword, the loader under another name.
        "import importlib\nb = importlib.import_module('cairn.bootstrap')\n",
        "import importlib\nb = importlib.import_module(name='cairn.bootstrap')\n",
        "from importlib import import_module as load\nm = load('memory_support')\n",
        "p = __import__('cairn.bootstrap.procedures')\n",
        "NAME = 'cairn.runtime.lease'\n",
    ],
)
def test_any_other_mention_of_a_guarded_module_fails_the_gate(source: str) -> None:
    """Refused where the gate decides, not passed over: ``triggers`` is
    what holds a module of the packages to its markers."""
    with pytest.raises(ValueError, match="the pass cannot see"):
        _triggers_of(ast.parse(source))


def test_the_pass_takes_no_name_or_path_for_a_reason() -> None:
    """A variable called ``lease``, an attribute called ``release``, the
    fixture's data path and a subprocess, whatever it is handed, are not
    grounds the pass takes for staying on SQLite; the lease itself,
    imported, is. What a subprocess reads is a reviewer's to say
    (``REVIEWED``)."""
    tree = ast.parse("""
import subprocess
from cairn.runtime.lease import DataDirectoryLease

def test_names_only(catalogue):
    lease = catalogue.path("c")
    old_lease, gate = lease, catalogue
    gate.release()

def test_the_lease(catalogue):
    DataDirectoryLease(catalogue.path("c"), None).acquire()

def test_another_process(catalogue):
    subprocess.run(["x", str(catalogue.path("c"))])

def test_an_unrelated_process(catalogue):
    subprocess.run(["true"])
    catalogue.path("c")
""")
    backup = _backup_names(tree)
    composed = _composed_names(tree)
    functions = _functions(tree)
    assert _own_triggers(functions["test_names_only"], backup, composed) == set()
    assert _own_triggers(functions["test_the_lease"], backup, composed) == {"composed"}
    assert _own_triggers(functions["test_another_process"], backup, composed) == set()
    assert (
        _own_triggers(functions["test_an_unrelated_process"], backup, composed) == set()
    )


def test_a_reviewed_entry_holds_only_for_the_source_it_was_reviewed_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, name = next(iter(REVIEWED))
    marker, digest, reason = REVIEWED[module, name]
    assert reason and digest == source_digest(module, name)
    assert _reviewed(module, name, {marker}) is None
    assert "marked" in str(_reviewed(module, name, set()))
    assert "marked" in str(_reviewed(module, name, {"tamper"}))
    monkeypatch.setitem(REVIEWED, (module, name), (marker, "0" * 16, reason))
    assert "source changed" in str(_reviewed(module, name, {marker}))
    assert any("source changed" in problem for problem in _misplaced(module))


def _records(
    paths: Sequence[str] = (),
) -> dict[str, list[dict[str, Any]]]:
    """What pytest collects and what it deselects in the table's modules,
    or in ``paths``, as pytest holds it: one collection in a subprocess,
    which starts no container and is given no ``-k`` or ``-m``, with the
    fixture's plugin writing each case's parameter values and marks."""
    targets = list(paths) or [f"tests/catalogue/{module}" for module in sorted(TABLE)]
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "collected.json"
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "--no-cov",
                "-p",
                "no:cacheprovider",
                *targets,
            ],
            cwd=ROOT,
            env={
                **os.environ,
                "CAIRN_REQUIRE_POSTGRES": "0",
                COLLECTED_ENV: str(target),
            },
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr
        records: dict[str, list[dict[str, Any]]] = json.loads(
            target.read_text(encoding="utf-8")
        )
    return records


def _backends(records: list[dict[str, Any]]) -> list[tuple[str, str, str | None]]:
    """Per collected case its module, its function with its other
    parameters, and its backend: the value of its ``store_backend``
    parameter, None for a case that has none. Refused: a value that is no
    backend; a case that asks for ``catalogue`` without one; and a case
    whose value and ``postgres`` mark disagree, which ``-m postgres`` would
    leave out or wrongly take in; and a case whose backend is parametrised
    jointly with another argument, since the counts of ``_unpaired`` prove
    a pair only where pytest generated the product; and, for the same
    reason, a case in reach of a ``pytest_generate_tests`` hook other than
    pytest's own, which parametrises without leaving a mark. No id is
    read.

    This guards against a mistake, not against a test written to deceive
    it: a plugin that removed cases without reporting them deselected
    would not be seen."""
    found: list[tuple[str, str, str | None]] = []
    for record in records:
        node, backend = record["node"], record["backend"]
        assert backend in (None, "sqlite", "postgres"), f"{node}: {backend!r}"
        assert (backend is not None) == record["catalogue"], (
            f"{node}: asks for the catalogue: {record['catalogue']}; "
            f"backend {backend!r}"
        )
        assert (backend == "postgres") == record["postgres_mark"], (
            f"{node}: runs on {backend}, "
            f"{'carries' if record['postgres_mark'] else 'lacks'} the postgres mark"
        )
        assert not record["joint"], (
            f"{node}: store_backend is parametrised together with another "
            "argument, so its cases are no product of backend and value"
        )
        assert not record["generators"], (
            f"{node}: {record['generators']} generates cases and leaves no "
            "mark, so nothing shows whether they are a product"
        )
        others = json.dumps(record["others"])
        found.append((record["module"], f"{record['function']}[{others}]", backend))
    return found


def _unpaired(
    collected: Sequence[tuple[str, str, str | None]],
    deselected: Sequence[tuple[str, str, str | None]],
    marked: bool,
    postgres_only: bool,
) -> list[str]:
    """What is wrong with one test function's cases, each given as its
    combination of other parameters and its backend. Combinations are
    counted, not named: two can hold the same objects. Unmarked, every
    combination is collected as often on PostgreSQL as on SQLite and
    nothing is deselected; marked, its PostgreSQL cases, as many per
    combination as its SQLite ones, are the deselected ones and nothing
    else is; a PostgreSQL-only test has only PostgreSQL cases."""
    kept = Counter((case, backend) for _, case, backend in collected)
    dropped = Counter((case, backend) for _, case, backend in deselected)
    cases = {case for case, _ in (*kept, *dropped)}
    problems: list[str] = []
    for case in sorted(cases):
        sqlite, postgres = kept[case, "sqlite"], kept[case, "postgres"]
        gone_sqlite, gone_postgres = dropped[case, "sqlite"], dropped[case, "postgres"]
        if postgres_only:
            fine = (
                not marked
                and postgres > 0
                and (sqlite, gone_sqlite, gone_postgres) == (0, 0, 0)
            )
        elif marked:
            fine = sqlite > 0 and (postgres, gone_sqlite, gone_postgres) == (
                0,
                0,
                sqlite,
            )
        else:
            fine = sqlite > 0 and (postgres, gone_sqlite, gone_postgres) == (
                sqlite,
                0,
                0,
            )
        if not fine:
            problems.append(
                f"{case}: collected sqlite {sqlite}, postgres {postgres}; "
                f"deselected sqlite {gone_sqlite}, postgres {gone_postgres}"
            )
    return problems


def test_cases_are_counted_per_combination_and_a_deselected_one_is_missed() -> None:
    """Two combinations that hold the same objects are two
    cases per backend, not duplicates; and with one of each backend
    deselected, from different combinations, the counts still match and
    the deselection is what gives it away."""
    two = [("m", "t[x]", "sqlite"), ("m", "t[x]", "postgres")] * 2
    assert _unpaired(two, [], marked=False, postgres_only=False) == []
    assert _unpaired(two[:2], two[2:], marked=False, postgres_only=False) != []
    assert _unpaired(two[:3], [], marked=False, postgres_only=False) != []
    sqlite = [("m", "t[x]", "sqlite")] * 2
    postgres = [("m", "t[x]", "postgres")] * 2
    assert _unpaired(sqlite, postgres, marked=True, postgres_only=False) == []
    assert _unpaired(sqlite, postgres[:1], marked=True, postgres_only=False) != []
    assert _unpaired(sqlite, [], marked=True, postgres_only=False) != []
    assert _unpaired(sqlite + postgres, [], marked=True, postgres_only=False) != []
    assert _unpaired(postgres, [], marked=False, postgres_only=True) == []
    assert _unpaired(postgres, sqlite, marked=False, postgres_only=True) != []
    assert _unpaired(two, [], marked=False, postgres_only=True) != []


def _record(**changes: Any) -> dict[str, Any]:
    return {
        "node": "tests/catalogue/test_audit.py::test_x[postgres]",
        "module": "test_audit.py",
        "function": "test_x",
        "backend": "postgres",
        "postgres_mark": True,
        "catalogue": True,
        "stays": [],
        "others": [],
        "joint": False,
        "generators": [],
        "skips": [],
    } | changes


def test_a_case_is_judged_by_its_value_and_its_mark_not_by_its_name() -> None:
    """The id says postgres and the mark is there, the value
    is SQLite: refused. The value is PostgreSQL and the mark is missing,
    which ``-m postgres`` would leave out: refused. A SQLite case whose id
    happens to hold the word: accepted."""
    assert _backends([_record(), _record(backend="sqlite", postgres_mark=False)]) == [
        ("test_audit.py", "test_x[[]]", "postgres"),
        ("test_audit.py", "test_x[[]]", "sqlite"),
    ]
    for refused in (
        _record(backend="sqlite"),
        _record(postgres_mark=False),
        _record(backend="oracle"),
        _record(catalogue=False),
        _record(backend=None, postgres_mark=False),
        _record(joint=True),
        _record(generators=["plugin conftest"]),
    ):
        try:
            _backends([refused])
        except AssertionError:
            continue
        raise AssertionError(f"accepted {refused}")


_JOINT = """
import pytest

pytest_plugins = ["support.catalogue_fixture"]


@pytest.mark.parametrize(
    "store_backend,variant",
    [
        pytest.param("sqlite", None, id="sqlite-one"),
        pytest.param("postgres", None, id="postgres-two", marks=pytest.mark.postgres),
    ],
)
def test_joint(catalogue, variant):
    pass


@pytest.mark.parametrize("variant", [None, None])
def test_product(catalogue, variant):
    pass


@pytest.mark.parametrize("store_backend", ["sqlite"])
def test_alone(store_backend):
    pass
"""


_HOOK = """
import pytest

pytest_plugins = ["support.catalogue_fixture"]


def test_hook(catalogue, variant):
    pass


def _generate(metafunc):
    metafunc.parametrize(
        "store_backend,variant",
        [
            pytest.param("sqlite", None, id="sqlite-one"),
            pytest.param(
                "postgres", None, id="postgres-two", marks=pytest.mark.postgres
            ),
        ],
    )


pytest_generate_tests = _generate
"""


def test_a_backend_parametrised_jointly_is_recorded_as_such(tmp_path: Path) -> None:
    """Through pytest itself: one ``parametrize`` that pairs
    the backend with another argument yields a SQLite case of one
    combination and a PostgreSQL case of another, holding the same objects
    and nothing deselected. The counts match; the record says joint and
    ``_backends`` refuses it. A product, and a backend parametrised alone,
    are not joint.

    A second case: the same two cases from a function bound to the
    module's ``pytest_generate_tests`` under another name. No mark shows
    it; the record names the generator and ``_backends`` refuses that."""
    (tmp_path / "test_joint_probe.py").write_text(_JOINT, encoding="utf-8")
    (tmp_path / "test_hook_probe.py").write_text(_HOOK, encoding="utf-8")
    target = tmp_path / "collected.json"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(tmp_path),
            "-c",
            os.devnull,
            str(tmp_path / "test_joint_probe.py"),
            str(tmp_path / "test_hook_probe.py"),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "CAIRN_REQUIRE_POSTGRES": "0",
            "PYTHONPATH": os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")]),
            COLLECTED_ENV: str(target),
        },
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr
    collected = json.loads(target.read_text(encoding="utf-8"))["collected"]
    joint = {record["function"]: record["joint"] for record in collected}
    assert joint == {
        "test_joint": True,
        "test_product": False,
        "test_alone": False,
        "test_hook": False,
    }
    generated = {record["function"]: record["generators"] for record in collected}
    assert generated == {
        "test_joint": [],
        "test_product": [],
        "test_alone": [],
        "test_hook": ["test_hook_probe.pytest_generate_tests"],
    }
    hooked = [record for record in collected if record["function"] == "test_hook"]
    assert {record["backend"] for record in hooked} == {"sqlite", "postgres"}
    assert hooked[0]["others"] == hooked[1]["others"]
    with pytest.raises(AssertionError, match="generates cases"):
        _backends(hooked)
    paired = [record for record in collected if record["function"] == "test_joint"]
    assert {record["backend"] for record in paired} == {"sqlite", "postgres"}
    assert paired[0]["others"] == paired[1]["others"]
    with pytest.raises(AssertionError, match="no product"):
        _backends(paired)


def test_the_collection_record_holds_values_and_marks() -> None:
    """The record is pytest's own: this module's cases have no backend and
    no mark; a converted module's have one of each kind."""
    records = _records()
    collected, deselected = records["collected"], records["deselected"]
    by_backend = Counter(record["backend"] for record in collected)
    assert by_backend["sqlite"] > 0 and by_backend["postgres"] > 0
    assert all(
        record["postgres_mark"]
        for record in collected
        if record["module"] in POSTGRES_ONLY
    )
    assert any(record["others"] for record in collected)
    # The fixture deselects the PostgreSQL case of each marked test.
    assert deselected and all(
        record["backend"] == "postgres" and record["stays"] for record in deselected
    )


def test_every_test_runs_once_per_backend_unless_marked() -> None:
    records = _records()
    collected = _backends(records["collected"])
    deselected = _backends(records["deselected"])
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for module in TABLE:
        functions = _functions(_tree(module))
        tests = [name for name in functions if name.startswith("test_")]
        by_function: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
        gone: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
        for found, target in ((collected, by_function), (deselected, gone)):
            for record in found:
                if record[0] == module:
                    target[record[1].split("[")[0]].append(record)
        assert sorted(by_function) == sorted(tests), module
        assert set(gone) <= set(tests), module
        for name in tests:
            marked = _markers(functions[name])
            if all(backend is None for _, _, backend in by_function[name]):
                assert not marked and not gone[name], f"{module}::{name}"
                counts[module]["none"] += 1
                continue
            assert len(marked) <= 1, f"{module}::{name}"
            problems = _unpaired(
                by_function[name],
                gone[name],
                marked=bool(marked),
                postgres_only=module in POSTGRES_ONLY,
            )
            assert problems == [], f"{module}::{name}: {problems}"
            for marker in marked:
                counts[module][marker] += 1
    assert {
        module: {
            reason: counts[module][reason] for reason in (*STAYS_ON_SQLITE, "none")
        }
        for module in TABLE
    } == TABLE


# --- The three packages of slice 4, PR C ----------------------------------------

PENDING_STATES = ("C2", "C3", "C4", "D")
# Every pull request of slice 4 has converted its tests, PR D's conformance
# conversion last: an entry still pending for any of them is refused (plan
# slice 4, PR C, "C4 refuses any entry still pending for a C PR; PR D
# refuses any pending for D").
CONVERTED = PENDING_STATES
STATES = frozenset(
    {"store-free", "both", SENDS_NOTHING, *PENDING_STATES, *STAYS_ON_SQLITE}
)
REASONED = frozenset({SENDS_NOTHING, *STAYS_ON_SQLITE})


@cache
def _package_records() -> dict[str, list[dict[str, Any]]]:
    return _records(CHECKED_PACKAGES)


def _entry_problems(name: str, state: str, reason: str) -> list[str]:
    problems = []
    if state not in STATES:
        problems.append(f"{name}: no such state {state!r}")
    if state in REASONED and not reason:
        problems.append(f"{name}: {state} without a reason")
    if state in CONVERTED:
        problems.append(
            f"{name}: still pending for {state}, which has converted its tests"
        )
    return problems


def _ast_problems(name: str, state: str) -> list[str]:
    """What the AST pass finds against a converted test: a test on both
    backends does nothing it finds; an exception's marker is the test's
    only one and agrees with what it finds, if anything. The pass reads
    functions of module level only, so a test it cannot find there, a
    method of a class, is refused rather than passed unseen."""
    module, _, function = name.partition("::")
    functions = _functions(_tree(module))
    if function not in functions:
        return [f"{name}: no test function {function!r} at the top of {module}"]
    found = triggers(module)[function]
    marked = _markers(functions[function])
    if state in ("both", SENDS_NOTHING):
        if found or marked:
            return [f"{name} is {state}: does {sorted(found)}, marked {sorted(marked)}"]
        return []
    if marked != {state}:
        return [f"{name} is {state}, marked {sorted(marked)}"]
    admitted = frozenset().union(*(ADMITS[t] for t in found)) if found else {state}
    if state not in admitted:
        return [f"{name} is {state} and does {sorted(found)}"]
    return []


def _inventory_problems(
    records: dict[str, list[dict[str, Any]]],
    inventory: dict[str, tuple[str, str]],
) -> list[str]:
    """Everything wrong between what was collected and deselected in the
    three packages and the inventory."""
    cases: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
    gone: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
    stays: dict[str, set[tuple[str, ...]]] = defaultdict(set)
    for found, target in ((records["collected"], cases), (records["deselected"], gone)):
        for record, case in zip(found, _backends(found), strict=True):
            name = identity(record["node"])
            target[name].append(case)
            stays[name].add(tuple(record["stays"]))
    skips: dict[str, set[str]] = defaultdict(set)
    for record in (*records["collected"], *records["deselected"]):
        skips[identity(record["node"])].update(record["skips"])
    problems = [
        f"{name}: collected or deselected, not in the inventory"
        for name in sorted((cases.keys() | gone.keys()) - inventory.keys())
    ]
    problems += [
        f"{name}: in the inventory, not collected"
        for name in inventory.keys() - cases.keys()
    ]
    for name in sorted(cases.keys() & inventory.keys()):
        state, reason = inventory[name]
        problems += _entry_problems(name, state, reason)
        backends = {backend for _, _, backend in (*cases[name], *gone[name])}
        if state == "store-free" or state in PENDING_STATES:
            if backends != {None} or gone[name] or stays[name] != {()}:
                problems.append(f"{name} is {state} and asks for the catalogue")
            continue
        if None in backends:
            problems.append(f"{name} is {state} and asks for no catalogue")
            continue
        marked = state in STAYS_ON_SQLITE
        if not marked and skips[name]:
            problems.append(
                f"{name} is {state} and carries {sorted(skips[name])}, so it "
                "may never run"
            )
        if stays[name] != {(state,) if marked else ()}:
            problems.append(f"{name} is {state}, marked {sorted(stays[name])}")
        unpaired = _unpaired(
            cases[name], gone[name], marked=marked, postgres_only=False
        )
        problems += [f"{name}: {problem}" for problem in unpaired]
        problems += _ast_problems(name, state)
    return problems


def test_the_inventory_names_every_test_of_the_three_packages_and_holds() -> None:
    assert _inventory_problems(_package_records(), load_inventory()) == []


def test_the_inventory_is_sorted_and_reads_whole() -> None:
    inventory = load_inventory()
    assert list(inventory) == sorted(inventory)
    assert all(in_checked(name.partition("::")[0]) for name in inventory)


def test_a_converted_test_without_its_fixture_fails_the_inventory() -> None:
    """Regression 1 (slice 4, PR C): one converted test of the real
    collection loses its backend fixture, so that it is collected once
    with no backend, as it was before C1. The inventory still says
    ``both`` and the gate refuses it; and a test the inventory takes for
    store-free that asks for the catalogue is refused too."""
    records = _package_records()
    inventory = load_inventory()
    converted = next(name for name, (state, _) in inventory.items() if state == "both")

    def without_fixture(record: dict[str, Any]) -> dict[str, Any]:
        return record | {"backend": None, "postgres_mark": False, "catalogue": False}

    kept = [r for r in records["collected"] if identity(r["node"]) == converted]
    removed = {
        "collected": [
            r for r in records["collected"] if identity(r["node"]) != converted
        ]
        + [without_fixture(r) for r in kept if r["backend"] == "sqlite"],
        "deselected": records["deselected"],
    }
    assert _inventory_problems(removed, inventory) == [
        f"{converted} is both and asks for no catalogue"
    ]
    assert _inventory_problems(
        records, inventory | {converted: ("store-free", "")}
    ) == [f"{converted} is store-free and asks for the catalogue"]
    # A test whose every case is deselected is still a test of the
    # packages: it must be in the inventory too.
    hidden = converted.rsplit("::", 1)[0] + "::test_deselected_and_unlisted"
    deselected = {
        "collected": records["collected"],
        "deselected": records["deselected"]
        + [_renamed(r, converted, hidden) for r in kept],
    }
    assert _inventory_problems(deselected, inventory) == [
        f"{hidden}: collected or deselected, not in the inventory"
    ]


def _renamed(record: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    """A record of the test ``old`` as one of the test ``new``."""
    return record | {
        "node": record["node"].replace(old, new, 1),
        "function": new.rsplit("::", 1)[1],
    }


def test_a_case_that_may_not_run_fails_the_inventory() -> None:
    """A ``both`` or ``sends-nothing`` test carrying ``skip``, ``skipif``
    or ``xfail``, whatever the condition, may never set the fixture up,
    and so escape the run-time check: refused. So is a test the AST pass
    cannot find, a method of a class, rather than passed unseen."""
    records = _package_records()
    inventory = load_inventory()
    for state in ("both", SENDS_NOTHING):
        name = next(n for n, (s, _) in inventory.items() if s == state)
        for mark in ("skip", "skipif", "xfail"):
            marked = {
                "collected": [
                    r | {"skips": [mark]} if identity(r["node"]) == name else r
                    for r in records["collected"]
                ],
                "deselected": records["deselected"],
            }
            assert _inventory_problems(marked, inventory) == [
                f"{name} is {state} and carries [{mark!r}], so it may never run"
            ]
    converted = next(name for name, (state, _) in inventory.items() if state == "both")
    module, function = converted.split("::")
    method = f"{module}::TestMoved::{function}"
    moved = {
        "collected": [
            _renamed(r, converted, method) if identity(r["node"]) == converted else r
            for r in records["collected"]
        ],
        "deselected": records["deselected"],
    }
    entries = {n: e for n, e in inventory.items() if n != converted}
    assert _inventory_problems(moved, entries | {method: inventory[converted]}) == [
        f"{method}: no test function 'TestMoved::{function}' at the top of {module}"
    ]


def test_an_entry_still_pending_for_a_pull_request_fails_the_inventory() -> None:
    """No entry may wait for C2, C3, C4 or D: each has converted its
    tests. A test that asks for no catalogue, as a pending one did, taken
    for one pending for each, is refused."""
    records = _package_records()
    inventory = load_inventory()
    assert not [n for n, (s, _) in inventory.items() if s in CONVERTED]
    pending = next(
        name
        for name, (state, _) in sorted(inventory.items())
        if state == "store-free" and name.startswith("tests/conformance/")
    )
    for state in CONVERTED:
        assert _inventory_problems(records, inventory | {pending: (state, "")}) == [
            f"{pending}: still pending for {state}, which has converted its tests"
        ]
