"""Golden response bytes for recall, recall-page and suggest.

A safety net for refactors that intend no behaviour change: each case is the
exact canonical bytes the authority layer budgets and discloses,
``_json(memory_value(result))``. Every per-run value is pinned in test code:
the clock is fixed, every UUID factory (ingest, mutation, recall and
transaction audit) is a seeded sequence, and the snapshot cursor entropy in
``cairn.authority.recall_snapshots.secrets`` is replaced by a seeded sequence.

Regenerate only deliberately, with ``CAIRN_WRITE_RECALL_FIXTURES=1``.
"""

import base64
import hashlib
import itertools
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import test_retrieval as support
from support import catalogue_scan
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store
from test_memory import _attribution_reads
from test_memory_pages import _AT
from test_semantic_ranking import (
    NOW as GRADED_NOW,
)
from test_semantic_ranking import (
    QUERY,
    EvidenceSource,
    packet,
    required_module,
    seed_state,
)

from cairn.authority import recall_snapshots
from cairn.authority.housekeeping_types import Suggest, SuggestionResult
from cairn.authority.memory import CairnMemory, _json
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import (
    Order,
    RecallContinue,
    RecallPage,
    RecallPageResult,
    TimeBasis,
)
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import Recall, RecallResult
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.projection.semantic_evidence import SemanticEvidenceSource
from cairn.screening import SecretScreen

FIXTURES = Path(__file__).parent / "fixtures" / "recall_bytes"
WRITE = os.environ.get("CAIRN_WRITE_RECALL_FIXTURES") == "1"

# Disjoint from every window the shared helpers hand out by default.
_INGEST_SEEDS = 0x30000000
_RECALL_SEED = 0x60000000
_AUDIT_SEED = 0x60080000

_LEXICAL_BODIES = (
    "quartz calibration baseline",
    "quartz calibration failed approach",
    "calibration rota for the cupboard",
    "unrelated lunch order",
)


def _token_sequence() -> Callable[[int], str]:
    counter = itertools.count()

    def token_urlsafe(nbytes: int) -> str:
        assert nbytes == 32
        digest = hashlib.sha256(f"recall-bytes-{next(counter)}".encode()).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    return token_urlsafe


@contextmanager
def _deterministic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Re-seed every identity and token source for one independent case."""
    with monkeypatch.context() as scoped:
        scoped.setattr(
            support, "_UUID_SEEDS", itertools.count(_INGEST_SEEDS, 0x00100000)
        )
        scoped.setattr(support, "_KEY_COUNTER", itertools.count(1))
        scoped.setattr(
            recall_snapshots,
            "secrets",
            SimpleNamespace(token_urlsafe=_token_sequence()),
        )
        yield


def _service(
    path: Path, source: SemanticEvidenceSource | None = None, *, now: Any
) -> CairnMemory:
    return CairnMemory(
        catalogue_store(path),
        CatalogueTransactions(
            catalogue_store(path),
            writer_gate=threading.Lock(),
            clock=lambda: now,
            uuid_factory=support._uuid_seq(_AUDIT_SEED),
        ),
        lambda: now,
        support._uuid_seq(_RECALL_SEED),
        SecretScreen(),
        semantic_evidence=source,
    )


def _recall(service: CairnMemory, command: Recall) -> RecallResult:
    result = service.recall(
        support._agent_actor(), command, correlation_id=support._CORRELATION_ID
    )
    assert isinstance(result, RecallResult), result
    return result


def _bytes(result: object) -> bytes:
    return _json(memory_value(result))


def _seed_lexical(path: Path) -> None:
    support._seed_catalogue(path)
    support._seed_agent(path, segments=())
    for minutes, body in enumerate(_LEXICAL_BODIES):
        support._ingest_facts(
            path, bodies=(body,), now=support._NOW + timedelta(minutes=minutes)
        )


def _lexical(path: Path, **options: Any) -> dict[str, bytes]:
    _seed_lexical(path)
    result = _recall(
        _service(path, now=_AT), Recall(support._SCOPE, "quartz calibration", **options)
    )
    return {"": _bytes(result)}


def case_recall_lexical(path: Path) -> dict[str, bytes]:
    return _lexical(path, relevant_only=False)


def case_recall_relevant_only(path: Path) -> dict[str, bytes]:
    return _lexical(path, relevant_only=True)


def case_recall_budget_cut(path: Path) -> dict[str, bytes]:
    _seed_lexical(path)
    service = _service(path, now=_AT)
    full = _recall(
        service, Recall(support._SCOPE, "quartz calibration", relevant_only=False)
    )
    cut = _recall(
        service,
        Recall(support._SCOPE, "quartz calibration", budget=1500, relevant_only=False),
    )
    assert cut.budget_exhausted and 0 < len(cut.hits) < len(full.hits)
    return {"": _bytes(cut)}


def case_recall_excerpts(path: Path) -> dict[str, bytes]:
    """Recorded from the code before the bound on excerpt searching: below the
    bound the whole packet is the same. In ``leftover`` the room left holds a
    record but no window."""
    support._seed_catalogue(path)
    support._seed_agent(path, segments=())
    for minutes, word in enumerate(("lathe", "kiln", "crane", "press")):
        support._ingest_facts(
            path,
            bodies=(f"{word} log. " * 40 + "quartz calibration " + f"{word} é. " * 60,),
            now=support._NOW + timedelta(minutes=minutes),
        )
    support._ingest_facts(path, bodies=("quartz note",), now=_AT)
    service = _service(path, now=_AT)
    parts = {}
    for name, budget in (("all", 16384), ("some", 2600), ("leftover", 800)):
        result = _recall(
            service,
            Recall(support._SCOPE, "quartz calibration", budget, max_hit_bytes=256),
        )
        parts[name] = _bytes(result)
    return parts


def _graded(path: Path, monkeypatch: pytest.MonkeyPatch, *, tie: bool) -> bytes:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    if tie:
        # Equal integer units: the tie-break orders by recency, then UUID.
        grades = document.partitions[1].grades
        document = replace(
            document,
            partitions=(
                document.partitions[0],
                replace(
                    document.partitions[1],
                    grades=(
                        replace(grades[0], score=0.8000001),
                        replace(grades[1], score=0.8000002),
                    ),
                ),
            ),
        )
    result = _recall(
        _service(path, EvidenceSource(document), now=GRADED_NOW),
        Recall(support._SCOPE, QUERY, budget=65536, relevant_only=False),
    )
    assert not result.semantic_degraded
    ids = [hit.fact.fact_id for hit in result.hits]
    assert ids == ([recent, old] if tie else [old, recent])
    return _bytes(result)


def case_recall_graded_distinct(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, bytes]:
    return {"": _graded(path, monkeypatch, tie=False)}


def case_recall_graded_tie(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, bytes]:
    return {"": _graded(path, monkeypatch, tie=True)}


def case_recall_semantic_degraded(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, bytes]:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(path, monkeypatch, "unknown")

    class Timeout(EvidenceSource):
        def search_with_evidence(
            self, query: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            super().search_with_evidence(query, limit, partition_keys)
            raise TimeoutError

    source = Timeout(packet(api, old, recent))
    result = _recall(
        _service(path, source, now=GRADED_NOW),
        Recall(support._SCOPE, QUERY, relevant_only=False),
    )
    assert result.semantic_degraded and source.calls == 1
    return {"": _bytes(result)}


def _pages(path: Path, store: SnapshotStore) -> CairnMemoryPages:
    return CairnMemoryPages(_service(path, now=_AT), store)


def case_recall_page_continued(path: Path) -> dict[str, bytes]:
    support._seed_catalogue(path)
    support._seed_agent(path, segments=())
    for minutes in range(7):
        support._ingest_facts(
            path,
            bodies=(f"deploy note {minutes}",),
            now=support._NOW + timedelta(minutes=minutes),
        )
    pages = _pages(path, SnapshotStore())
    first = pages.recall_page(
        support._agent_actor(),
        RecallPage(support._SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=3),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(first, RecallPageResult) and first.next_cursor is not None
    following = pages.recall_continue(
        support._agent_actor(),
        RecallContinue(support._SCOPE, first.next_cursor, 16384, 3),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(following, RecallPageResult)
    return {"first": _bytes(first), "continuation": _bytes(following)}


def case_recall_page_single(path: Path) -> dict[str, bytes]:
    support._seed_catalogue(path)
    support._seed_agent(path, segments=())
    support._ingest_facts(path, bodies=("solo memory",))
    store = SnapshotStore()
    result = _pages(path, store).recall_page(
        support._agent_actor(),
        RecallPage(support._SCOPE, "solo"),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallPageResult) and result.next_cursor is None
    assert store.usage() == (0, 0)
    return {"": _bytes(result)}


_PLAIN: dict[str, Callable[[Path], dict[str, bytes]]] = {
    "recall_lexical": case_recall_lexical,
    "recall_relevant_only": case_recall_relevant_only,
    "recall_budget_cut": case_recall_budget_cut,
    "recall_excerpts": case_recall_excerpts,
    "recall_page": case_recall_page_continued,
    "recall_page_single": case_recall_page_single,
}
_GRADED: dict[str, Callable[[Path, pytest.MonkeyPatch], dict[str, bytes]]] = {
    "recall_graded_distinct": case_recall_graded_distinct,
    "recall_graded_tie": case_recall_graded_tie,
    "recall_semantic_degraded": case_recall_semantic_degraded,
}
CASES = sorted([*_PLAIN, *_GRADED])


def _compute(
    name: str, path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, bytes]:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _deterministic(monkeypatch):
        if name in _PLAIN:
            parts = _PLAIN[name](path)
        else:
            parts = _GRADED[name](path, monkeypatch)
    return {
        "_".join(filter(None, (name, part))) + ".json": data
        for part, data in parts.items()
    }


@pytest.mark.parametrize("name", CASES)
def test_response_bytes_match_golden_fixture(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    computed = _compute(name, tmp_path / "catalogue", monkeypatch)
    if WRITE:
        FIXTURES.mkdir(parents=True, exist_ok=True)
        for filename, data in computed.items():
            (FIXTURES / filename).write_bytes(data)
    for filename, data in computed.items():
        fixture = FIXTURES / filename
        assert fixture.is_file(), (
            f"missing {fixture}; regenerate with CAIRN_WRITE_RECALL_FIXTURES=1"
        )
        assert data == fixture.read_bytes(), filename


def test_every_case_is_stable_across_independent_setups(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in CASES:
        first = _compute(name, tmp_path / name / "first", monkeypatch)
        second = _compute(name, tmp_path / name / "second", monkeypatch)
        assert first == second, name


@pytest.mark.parametrize(
    ("selected", "expected"),
    [
        pytest.param(
            False,
            "0240945ca65cd5e06c1fc47ba81350fd0b2efc7769bcbadff7b347bbea9a0692",
            id="observation",
        ),
        pytest.param(
            True,
            "ed6e616196037c1e9a863f2c45d3db583f41899c0885cde1868d1d9fd8f08bde",
            id="selected-fact",
        ),
    ],
)
def test_suggest_response_bytes_match_golden_digest(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected: bool,
    expected: str,
) -> None:
    # The fused ranking pins use the old bytes are exactly the new ones with the
    # fused/v1 policy put back to lexical-age/v2's, each recall hit's score
    # 1.0 or 0.983871 (body-words ranks 1 and 2) put back to
    # 2.2419354838709675, and budget_consumed restored to match.
    with _deterministic(monkeypatch):
        support._seed_catalogue(tmp_path)
        support._seed_agent(tmp_path, segments=())
        first, _ = support._ingest_facts(
            tmp_path, bodies=("quartz calibration", "quartz calibration reference")
        )
        command = (
            Suggest(support._SCOPE, fact_ids=(first,))
            if selected
            else Suggest(support._SCOPE, observation="quartz calibration")
        )
        with catalogue_scan.recording(tmp_path) as sent:
            result = _service(tmp_path, now=_AT).suggest(
                support._agent_actor(), command, correlation_id=support._CORRELATION_ID
            )
    assert isinstance(result, SuggestionResult) and result.items
    assert hashlib.sha256(_bytes(result)).hexdigest() == expected
    # Recall and final revalidation each read the shared assertion. The
    # selected-fact case also reads its root assertion once through history.
    reads = 2
    assert list(map(len, _attribution_reads(sent))) == [1] * (reads + selected)
