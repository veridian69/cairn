"""Fault injection for inner pytest runs checking catalogue admission guards.

These faults simulate a missing fixture lookup, a body that uses no store,
an application that touches its data directory, a served test that
never marks operations as its own, a body that ends in a skip or an
xfail once it has used its store or that marks itself as expected to fail,
or a set-up that skips after the catalogue's.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from support import catalogue_fixture, catalogue_rows

FAULT_ENV = "CAIRN_TEST_BACKEND_FAULT"
INVENTORY_ENV = "CAIRN_TEST_BACKEND_INVENTORY"
FAULTS = (
    "fallback",
    "skip-body",
    "unserved",
    "undriven",
    "skip-late",
    "xfail-late",
    "xfail-mark-late",
    "skip-setup",
)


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
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    yield
    if _fault() == "skip-setup":
        pytest.skip("a skip in set-up")


# Innermost, so that pytest sees a mark added here as one the body added.
@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    fault = _fault()
    if fault == "fallback":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(catalogue_rows, "_owner", lambda path: None)
            return (yield)
    if fault == "unserved":
        from cairn.runtime.ownership import Owned, Owner

        acquire = Owner.acquire

        def touches_data(owner: Owner) -> Owned:
            (owner._config.paths.data / "unexpected-file").write_bytes(b"probe")
            return acquire(owner)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Owner, "acquire", touches_data)
            return (yield)
    if fault == "undriven":
        from support import served

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(served, "_DRIVING", _Unmarked())
            return (yield)
    if fault == "skip-late":
        yield
        pytest.skip("a late skip")
    if fault == "xfail-late":
        yield
        pytest.xfail("a late xfail")
    if fault == "xfail-mark-late":
        yield
        item.add_marker(pytest.mark.xfail(reason="a late mark"))
        raise AssertionError("an expected failure")
    return (yield)


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    return True if _fault() == "skip-body" else None
