"""The store scopes one request holds, counted (slice 5, PR 5.2's evidence
read and PR 5.4's retrieval; design note 2, decisions 9 and 10, and design
note 4, build condition 3). Moved here from ``tests/authority/
test_evidence_read.py`` so that the evidence read and retrieval share one
instrument. Never imported by ``src/``.

It guards against drift, not an adversary: a read left open across an
adapter call or an audit append, or a second store scope taken while one is
held, is what it counts.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from cairn.catalogue.store import CatalogueStore


class Scopes:
    """The store scopes one request holds: how many are open at once, and,
    at each write entered, each Attic fetch and search and each index
    search, how many reads are open."""

    def __init__(self) -> None:
        self.reads = 0
        self.opened = 0
        self.held = 0
        self.most = 0
        self.at_write: list[int] = []
        self.at_fetch: list[int] = []
        self.at_search: list[int] = []
        self.at_index: list[int] = []

    @contextmanager
    def entered(self, block: Any, *, read: bool) -> Iterator[Any]:
        if not read:
            self.at_write.append(self.reads)
        with block as connection:
            self.held += 1
            self.most = max(self.most, self.held)
            self.reads += read
            self.opened += read
            try:
                yield connection
            finally:
                self.held -= 1
                self.reads -= read


class TrackedStore:
    """A store whose every read and write is counted in ``scopes``; the
    rest is the inner store's."""

    def __init__(self, inner: CatalogueStore, scopes: Scopes) -> None:
        self._inner = inner
        self._scopes = scopes

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def read(self) -> Any:
        return self._scopes.entered(self._inner.read(), read=True)

    def write(self) -> Any:
        return self._scopes.entered(self._inner.write(), read=False)


class _Released(Scopes):
    def entered(self, block: Any, *, read: bool) -> Any:
        assert read or self.reads == 0, "a write entered while a read is open"
        return super().entered(block, read=read)


def released_store(inner: CatalogueStore) -> CatalogueStore:
    """``inner``, failing the test at a write entered while a read is open:
    on PostgreSQL that is a second pool connection."""
    return cast(CatalogueStore, TrackedStore(inner, _Released()))
