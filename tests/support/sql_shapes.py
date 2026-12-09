"""The registry's completeness, kept by the whole SQLite suite (plan slice
3, "PR C addendum: the statement registry", point 7 and round 1 answer 5).

Always on: ``support.postgres`` names this module in ``pytest_plugins``, so
it loads wherever that plugin does. It wraps the SQLite store's
``execute`` and ``executemany``. A statement whose shape is not in the
packaged registry fails the test at the call when its **producer** is
Cairn's: the innermost frame above the seam, under the checkout's
``src/cairn`` or ``tests``, that is not a listed forwarder
(``support.pg_statements.FORWARDERS``), when that frame is under
``src/cairn`` and not in an adapter module. Every other frame, the
standard library's and site-packages' above all, is transparent, so a
statement called back from ``contextlib`` is still its caller's. SQL a
test supplies itself, directly or through a forwarder, and the adapters'
own SQL are outside it. A statement whose stack holds no frame of either
(``connection.execute`` as a thread's target, for instance) is
unattributed, and fails like a producer's: the plugin fails closed. The
frame is examined only on a miss, unless the log is on. There is no
exemption: every shape a producer issues is in the registry or fails.

A miss fails the test at the end of the phase it happened in, setup, call
or teardown, even if a handler swallowed the failure raised at the call or
it happened on another thread. When the plugin installs, it requires the
imported ``cairn`` package to be the checkout's ``src/cairn``, since its
frames are recognised by that path.

Observation closes at one point, this plugin's trylast
``pytest_sessionfinish``, which under one lock restores the store's
methods (the wrappers stop recording and failing), drains the ledger and
sets the failing exit status if it drained a miss, before the capture log
is written and, under xdist, before the worker's result is published; a
statement issued after that point, by a hook wrapper's code after its
``yield``, at interpreter exit or from a finaliser, is not observed.
A miss recorded before it, after the last test's teardown, from a session
hook or a thread still running, fails the session with a non-zero exit
and is listed in the terminal summary. Under xdist each worker closes its
own observation so, and hands the remainder to the controller in its
``workeroutput``, which fails the same way.

A residual limitation, accepted rather than closed: a statement's producer
is its innermost frame that is not transparent, so Cairn SQL whose
innermost such frame is a test's counts as the test's own and is outside
the check. That covers an asyncio callback scheduled by ``src/cairn`` and
run by a loop a test drives, a ``weakref.finalize`` armed in
``src/cairn`` and fired under a test's frame, and a forwarding proxy
compiled under ``tests/``. None exists today, and a static test refuses
the third under ``tests/support`` when it forwards directly and
positionally (an alias or indirect forwarding is outside that scan); at
worst such a statement is refused on
PostgreSQL, since the store sends only registered shapes.

With ``CAIRN_SQL_SHAPE_LOG`` set to a directory, each process writes one
file there at the end of its session: every raw text it saw, the method,
and the producer site (``src/cairn/...py:line``) or none.

``--sql-shapes-bootstrap`` records misses without failing, for the first
capture before a registry exists. The generator's options are
``support.pg_statements``'s; see that module.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from cairn.catalogue.pg_statements import StatementRegistry

LOG_ENV = "CAIRN_SQL_SHAPE_LOG"
BOOTSTRAP_OPTION = "--sql-shapes-bootstrap"

_SELF = os.path.abspath(__file__)
_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
_SRC_CAIRN = os.path.join(_SRC, "cairn") + os.sep
_TESTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..")) + os.sep
# The producer of a statement whose stack holds no frame of the checkout's
# src/cairn or tests: it fails on a miss, and is logged as no producer.
UNATTRIBUTED = "<unattributed>"
_SEAM_MODULES = frozenset(
    os.path.join(_SRC_CAIRN, "catalogue", name)
    for name in ("store.py", "sqlite_store.py")
)

# Not a file: the name only has to end as the store implementation's does.
WRAPPER_FILENAME = os.path.join("<support.sql_shapes>", "sqlite_store.py")
_WRAPPERS = """
def execute(self, sql, parameters=(), /):
    observe("execute", sql, _getframe(1))
    return base_execute(self, sql, parameters)


def executemany(self, sql, parameters, /):
    observe("executemany", sql, _getframe(1))
    return base_many(self, sql, parameters)
"""

_lock = threading.Lock()
# (method, raw text, producer site or None) for the log.
_seen: set[tuple[str, str, str | None]] = set()
# Misses in the current test, which fail it even if a handler swallowed
# the failure raised at the call, or it happened on another thread.
_misses: list[str] = []
_state: dict[str, Any] = {}
# The workeroutput key under which an xdist worker hands its remainder on.
_WORKER_MISSES = "cairn_sql_shape_misses"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("cairn sql shapes")
    group.addoption(
        BOOTSTRAP_OPTION,
        action="store_true",
        default=False,
        help="record statements whose shape is not registered without failing",
    )
    from support.pg_statements import add_generator_options

    add_generator_options(group)


def _relative(filename: str) -> str:
    return "src/" + os.path.relpath(filename, _SRC).replace(os.sep, "/")


class Classifier:
    """Decides a statement's producer from the stack. Built from the
    tool's lists, so the static tests and this agree."""

    def __init__(
        self,
        forwarders: frozenset[tuple[str, str]],
        adapters: frozenset[str],
        *,
        skip: frozenset[str] = frozenset(),
    ) -> None:
        self._forwarders = forwarders
        self._adapters = frozenset(os.path.join(_SRC, path) for path in adapters)
        self._skip = _SEAM_MODULES | {_SELF, WRAPPER_FILENAME} | skip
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
                relative = _relative(filename)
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


def _registry(bootstrap: bool) -> StatementRegistry:
    from cairn.catalogue.pg_statements import (
        FORMAT,
        StatementRegistry,
        packaged_registry,
    )

    try:
        return packaged_registry("sqlite")
    except FileNotFoundError:
        if not bootstrap:
            raise
        return StatementRegistry.from_document(
            {"format": FORMAT, "statements": []}, dialect="sqlite"
        )


class ProvenanceError(RuntimeError):
    """The imported ``cairn`` is not the checkout's ``src/cairn``."""


def verify_provenance(package_file: str | None = None) -> None:
    """Refuses a ``cairn`` imported from anywhere but the checkout's
    ``src/cairn`` (an installed wheel, say), whose frames the classifier
    would not recognise as Cairn's."""
    if package_file is None:
        import cairn

        package_file = cairn.__file__ or ""
    if os.path.abspath(package_file) != os.path.join(_SRC_CAIRN, "__init__.py"):
        raise ProvenanceError(
            f"cairn is imported from {package_file}, not from {_SRC_CAIRN}"
        )


def install(
    registry: StatementRegistry,
    classifier: Classifier,
    *,
    fail: bool,
    log: bool,
    package_file: str | None = None,
) -> Callable[[], None]:
    """Wraps the SQLite store's methods; returns the function that
    restores them. Tests of this plugin install it with their own
    registry and restore it afterwards. ``package_file`` stands in for
    ``cairn.__file__`` in the provenance check's own test."""
    verify_provenance(package_file)
    from cairn.catalogue import sqlite_store

    base_execute = sqlite_store._Connection.execute
    base_many = sqlite_store._WriteConnection.executemany
    lookup = registry.lookup

    # Set by restore, under _lock when the session closes observation:
    # from then on a wrapper still running records nothing and fails nothing.
    closed: list[bool] = []

    def observe(method: str, sql: str, frame: FrameType | None) -> None:
        found = lookup(sql)
        if found is not None and not log:
            return
        producer = classifier.producer(frame)
        text = f"statement shape not registered, produced at {producer}: {sql[:200]!r}"
        with _lock:
            if closed:
                return
            if log:
                _seen.add((method, sql, None if producer == UNATTRIBUTED else producer))
            if found is None and producer is not None and fail:
                _misses.append(text)
            else:
                return
        pytest.fail(text, pytrace=False)

    # _WriteConnection.execute reaches this one through super(), so every
    # seam execute passes here exactly once. The wrappers are compiled under
    # a file name ending in sqlite_store.py, so that code which locates an
    # error at the deepest frame outside the store implementation
    # (transports/rest/middleware.py) still finds the caller.
    namespace: dict[str, Any] = {
        "observe": observe,
        "base_execute": base_execute,
        "base_many": base_many,
        "_getframe": sys._getframe,
    }
    exec(compile(_WRAPPERS, WRAPPER_FILENAME, "exec"), namespace)  # noqa: S102
    execute = namespace["execute"]
    executemany = namespace["executemany"]

    sqlite_store._Connection.execute = execute  # type: ignore[method-assign]
    sqlite_store._WriteConnection.executemany = executemany  # type: ignore[method-assign]

    def restore() -> None:
        closed.append(True)
        sqlite_store._Connection.execute = base_execute  # type: ignore[method-assign]
        sqlite_store._WriteConnection.executemany = base_many  # type: ignore[method-assign]

    return restore


def default_classifier() -> Classifier:
    from support.pg_statements import ADAPTER_MODULES, FORWARDERS

    return Classifier(FORWARDERS, ADAPTER_MODULES)


def pytest_configure(config: pytest.Config) -> None:
    bootstrap = bool(config.getoption(BOOTSTRAP_OPTION))
    _state["log"] = os.environ.get(LOG_ENV) or None
    _state["restore"] = install(
        _registry(bootstrap),
        default_classifier(),
        fail=not bootstrap,
        log=_state["log"] is not None,
    )


def pytest_unconfigure(config: pytest.Config) -> None:
    restore = _state.pop("restore", None)
    if restore is not None:
        restore()


def _checked() -> Iterator[None]:
    """Fails the phase with every miss recorded since the last check. The
    ledger is never cleared unread: a miss on a thread that outlives a test
    fails the next phase to end rather than none."""
    try:
        return (yield)
    finally:
        with _lock:
            missed = list(_misses)
            _misses.clear()
        if missed:
            pytest.fail("\n".join(missed), pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    return (yield from _checked())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    return (yield from _checked())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    return (yield from _checked())


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    """The controller collects what a worker drained at its finish."""
    output = getattr(node, "workeroutput", None) or {}
    _state.setdefault("worker_misses", []).extend(output.get(_WORKER_MISSES, []))


def pytest_terminal_summary(terminalreporter: Any) -> None:
    unreported = _state.get("unreported")
    if unreported:
        terminalreporter.write_sep("=", "statement misses after the last test")
        for line in unreported:
            terminalreporter.write_line(line)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Where observation closes, at one atomic point: under one lock, stop
    observing (restore the store's methods), drain the ledger, and fail
    the session if anything was drained (a worker hands its remainder to
    the controller in ``workeroutput``, published after this hook); only
    then is the log written."""
    with _lock:
        restore = _state.pop("restore", None)
        if restore is not None:
            restore()
        missed = list(_misses)
        _misses.clear()
        output = getattr(session.config, "workeroutput", None)
        if output is not None:
            output[_WORKER_MISSES] = missed
        else:
            missed = _state.pop("worker_misses", []) + missed
        if missed:
            _state["unreported"] = missed
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        entries = sorted(_seen, key=lambda e: (e[0], e[1], e[2] or ""))
    directory = _state.get("log")
    if directory is None:
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    path = Path(directory) / f"shapes-{worker}-{os.getpid()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = [
        {"method": method, "sql": sql, "producer": producer}
        for method, sql, producer in entries
    ]
    path.write_text(json.dumps(document, indent=0, sort_keys=True) + "\n")
