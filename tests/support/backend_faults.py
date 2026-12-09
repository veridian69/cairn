"""Faults for the inner pytest runs that prove the catalogue fixture's
run-time check is wired to real converted tests (plan slice 4, PR C,
regressions 2 and 3, and the store-free check), not only that its rules
hold. ``tests/support/test_catalogue_rows.py`` loads it into an inner run
of one test with ``-p support.backend_faults``; without its variables it
does nothing.

``FAULT_ENV`` names one fault, applied to every test of the run:

* ``fallback``: ``support.catalogue_rows._owner`` finds no catalogue for
  the length of the test's body, so its helpers fall back to SQLite;
* ``prebound``: once the body has run, a ``connect`` bound by
  ``from sqlite3 import connect`` before any guard existed opens a
  catalogue file in the test's directory, and its refusal is swallowed;
* ``skip-body``: the body is not run (``pytest_pyfunc_call`` answers for
  it), so its store is handed out and sent nothing.
* ``unserved``: ``support.served.store_block`` gives no ``store:`` block
  for the length of the body, so a test that serves composes its server
  on SQLite;
* ``undriven``: ``support.served.driving`` marks nothing for the length of
  the body, so no store block a served application enters is the test's.

``INVENTORY_ENV`` names an inventory file the fixture reads instead of its
own, from the start of the run.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

# Bound at import, before any guard is entered: what an attribute patch of
# ``sqlite3.connect`` never sees.
from sqlite3 import connect

import pytest

from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from support import catalogue_fixture, catalogue_rows

FAULT_ENV = "CAIRN_TEST_BACKEND_FAULT"
INVENTORY_ENV = "CAIRN_TEST_BACKEND_INVENTORY"
FAULTS = ("fallback", "prebound", "skip-body", "unserved", "undriven")


class _Unmarked:
    """In the place of ``served._DRIVING``: it is never set."""

    def set(self, value: object) -> None:
        return None

    def reset(self, token: None) -> None:
        return None

    def get(self) -> None:
        return None


def _fault() -> str | None:
    fault = os.environ.get(FAULT_ENV) or None
    if fault is not None and fault not in FAULTS:
        raise pytest.UsageError(f"{FAULT_ENV}: no such fault {fault!r}")
    return fault


def pytest_configure(config: pytest.Config) -> None:
    _fault()
    inventory = os.environ.get(INVENTORY_ENV)
    if inventory:
        catalogue_fixture.INVENTORY = Path(inventory)
        catalogue_fixture._states.cache_clear()
        catalogue_fixture._sends_nothing.cache_clear()
        catalogue_fixture._store_free.cache_clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    fault = _fault()
    if fault == "fallback":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(catalogue_rows, "_owner", lambda path: None)
            return (yield)
    if fault in ("unserved", "undriven"):
        # Imported here: the module composes a server, and an inner run of
        # a test that serves nothing should not load one.
        from support import served
    if fault == "unserved":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(served, "store_block", lambda database, directory: None)
            return (yield)
    if fault == "undriven":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(served, "_DRIVING", _Unmarked())
            return (yield)
    result = yield
    if fault == "prebound":
        directory: Path = item.funcargs["tmp_path"]  # type: ignore[attr-defined]
        try:
            connect(directory / CATALOGUE_FILENAME).close()
        except pytest.fail.Exception:
            pass  # swallowed: the fixture must fail the test all the same
    return result


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    return True if _fault() == "skip-body" else None
