"""The PostgreSQL catalogue behind ``memory_support.Instance``.

``memory_support.Instance(root)`` is built by its tests directly, with no
fixture argument, so the database it needs comes from here:

* ``_memory_catalogue``, autouse, records the running test. Nothing is
  created unless an ``Instance`` asks: the first one builds, for the test,
  one PostgreSQL ``Catalogue`` of ``support.catalogue_fixture`` (on the
  run's one server, a database per instance cloned from the template),
  whose root is in the test's own ``tmp_path``; every instance of the test
  is a catalogue of it (``Catalogue.create_at``). The catalogue is entered
  with ``support.catalogue_rows``, so the instance's rows are written and
  read through the same helpers as the conformance harness's, and is
  closed, its databases dropped, when the test ends.
* ``pytest_collection_modifyitems`` gives the ``postgres`` mark to every
  test whose code reaches ``memory_support.Instance``: the test function,
  the fixtures it asks for and the module-level functions they call,
  transitively, by the names their code objects use. ``-m`` and
  ``CAIRN_REQUIRE_POSTGRES`` select by the mark. A test the pass misses is
  not silently run: the server is asked for through ``server_for``, which
  fails a test without the mark.

Outside a pytest run ``support.disposable.disposable_instances`` puts a
catalogue of its own on the same stack, for the Garden fixture and the
real-work demo.
"""

from __future__ import annotations

import inspect
import types
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest

if TYPE_CHECKING:
    from cairn.runtime.config import StoreConfig
    from support.catalogue_fixture import Catalogue

MARKER = "postgres"
FIXTURE = "memory_support.Instance"
# What marks the PostgreSQL ``Instance`` class (``memory_support``).
SENTINEL = "on_postgres"
MODULE = "memory_support"


class _Test:
    """The running test's catalogue, built when an instance first asks."""

    def __init__(self, request: pytest.FixtureRequest) -> None:
        self.request = request
        self.built: Catalogue | None = None

    def catalogue(self) -> Catalogue:
        if self.built is not None:
            return self.built
        from support import catalogue_rows
        from support.catalogue_fixture import Catalogue
        from support.postgres import server_for

        config = self.request.config
        server = server_for(config, FIXTURE)
        tmp_path: Path = self.request.getfixturevalue("tmp_path")
        root = tmp_path / ".memory-catalogues"
        root.mkdir()
        built = Catalogue(root, server=server)
        catalogue_rows.enter(built)
        self.built = built
        return built

    def close(self) -> None:
        if self.built is None:
            return
        from support import catalogue_rows

        catalogue_rows.leave(self.built)
        try:
            self.built.close()
        finally:
            self.built = None


_CURRENT: list[_Test] = []


def current() -> Catalogue:
    """The running test's PostgreSQL catalogue, built on first use."""
    if not _CURRENT:
        raise RuntimeError(
            f"{FIXTURE} is built inside a pytest test or, outside one, inside "
            "support.disposable.disposable_instances"
        )
    return _CURRENT[-1].catalogue()


def catalogue_at(data: Path, instance_id: UUID, now: datetime) -> None:
    """A catalogue of the running test's PostgreSQL ``Catalogue`` at the
    data path ``data``, initialised for ``instance_id`` at ``now``, unless
    one is there already: for a test that builds its stores from the path
    (``support.store.catalogue_store``) and composes no server."""
    catalogue = current()
    if catalogue.name_of(data) is None:
        catalogue.create_at(data, instance_id, now)


def store_for(data: Path, instance_id: UUID, now: datetime) -> StoreConfig:
    """A catalogue of the running test's PostgreSQL ``Catalogue`` at the data
    path ``data``, initialised for ``instance_id`` at ``now``, as the
    ``store:`` block a configuration names it by. Its
    rows are written and read through ``support.catalogue_rows`` by
    ``data``; the password file is beside ``data``, not in the test's
    credentials directory. Asked again for the same ``data``, as a test
    that builds its configuration twice does, it names the catalogue
    already there. A test that reaches this function carries the
    ``postgres`` mark itself: the pass below gives it only to tests that
    reach ``Instance``."""
    from support.served import store_block

    catalogue_at(data, instance_id, now)
    catalogue = current()
    name = catalogue.name_of(data)
    assert name is not None
    return store_block(catalogue.database(name), data.parent / f"{data.name}-store")


def hand_over(data: Path) -> None:
    """Before an application or an offline command takes the catalogue at
    ``data`` (``store_for``), and between two of them: wait until nobody
    holds its lease (``Catalogue.hand_over``)."""
    catalogue = current()
    name = catalogue.name_of(data)
    if name is None:
        raise KeyError(data)
    catalogue.hand_over(name)


def composed_at[T](data: Path, build: Callable[[], T]) -> tuple[T, Any]:
    """``build()``, which composes one application for the catalogue at
    ``data`` (``store_for``), after a hand-over, and the application's
    store handle (``support.served.composed``): what a test passes to
    ``CatalogueTransactions`` to stand in for a worker of the running
    server, under the server's own lease."""
    from support.served import composed

    catalogue = current()
    name = catalogue.name_of(data)
    if name is None:
        raise KeyError(data)
    catalogue.hand_over(name)
    return composed(catalogue, name, build)


def restarted(data: Path) -> None:
    """A process restart for the catalogue at ``data`` (``catalogue_at``):
    the test's store is closed and its lease released, so the next
    ``support.store.catalogue_store(data)`` is a new store that takes the
    lease anew (``Catalogue.reopen``), after nobody holds it."""
    catalogue = current()
    name = catalogue.name_of(data)
    if name is None:
        raise KeyError(data)
    catalogue.reopen(name)
    catalogue.hand_over(name)


@pytest.fixture(autouse=True)
def _memory_catalogue(request: pytest.FixtureRequest) -> Iterator[None]:
    test = _Test(request)
    _CURRENT.append(test)
    try:
        yield
    finally:
        _CURRENT.remove(test)
        test.close()


# --- Which tests reach the instance -------------------------------------------


def _reaches(value: object) -> bool:
    return getattr(value, SENTINEL, False) is True or (
        isinstance(value, types.ModuleType) and value.__name__ == MODULE
    )


def _codes(code: types.CodeType) -> Iterator[types.CodeType]:
    yield code
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from _codes(constant)


def _function(value: object) -> types.FunctionType | None:
    while not isinstance(value, types.FunctionType):
        # Only what the object really has. ``unittest.mock.call`` answers any
        # name with a new object, a chain without an end that fills the memory.
        if not any(
            inspect.getattr_static(value, name, None) is not None
            for name in ("__wrapped__", "_get_wrapped_function")
        ):
            return None
        wrapped = (
            getattr(value, "__wrapped__", None)
            or getattr(value, "_get_wrapped_function", lambda: None)()
        )
        if wrapped is None or wrapped is value:
            return None
        value = wrapped
    return value


def reaches_instance(functions: list[Any], *, module_fixture: bool = False) -> bool:
    """Whether any of ``functions``, or a module-level function their code
    names, transitively, names ``Instance`` where the PostgreSQL class or
    the ``memory_support`` module is in reach: imported by that code, a
    global, or, with
    ``module_fixture``, a fixture of that name, which loads the module from
    its file (``tests/client/test_arrival_briefing.py``)."""
    seen: set[int] = set()
    pending = [found for found in map(_function, functions) if found is not None]
    while pending:
        function = pending.pop()
        if id(function) in seen:
            continue
        seen.add(id(function))
        scope = function.__globals__
        module_in_reach = module_fixture or any(
            _reaches(value) for value in scope.values()
        )
        for code in _codes(function.__code__):
            # ``from memory_support import Instance`` inside the function.
            if MODULE in code.co_names and "Instance" in code.co_names:
                return True
            for name in code.co_names:
                value = scope.get(name)
                if getattr(value, SENTINEL, False) is True:
                    return True
                if name == "Instance" and module_in_reach:
                    return True
                called = _function(value)
                if called is not None and called.__module__ == function.__module__:
                    pending.append(called)
    return False


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Before -m deselects, as ``support.postgres`` marks its own fixtures.
    for item in items:
        function = getattr(item, "function", None)
        if function is None:
            continue
        info = getattr(item, "_fixtureinfo", None)
        fixtures = [
            definition.func
            for definitions in (info.name2fixturedefs.values() if info else ())
            for definition in definitions
        ]
        named = MODULE in getattr(item, "fixturenames", ())
        if reaches_instance([function, *fixtures], module_fixture=named):
            item.add_marker(MARKER)
