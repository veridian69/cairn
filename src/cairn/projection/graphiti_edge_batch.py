"""Pinned resolve_edge micro-batching compatibility seam (P-87).

Graphiti 0.31.2 issues one ``dedupe_edges.resolve_edge`` provider call
per extracted edge — 69.2% of all provider busy time in the P-86
calibration (measured on 0.30.2). This module coalesces concurrent calls into combined
calls on the medium model path: measured 27 August 2026, batch-on-small
lost dedup accuracy against single calls (11/15 vs 13/15) while
batch-on-medium matched them (13/15), with zero false duplicates
either way. Delete it when the pinned dependency batches edge
resolution itself.

The combined prompt carries the same duplicate and contradiction rules as
the pinned library's single ``resolve_edge`` prompt, reworded per item, and
its three worked examples verbatim. The examples are not decoration: with
the 0.31.2 rules and no examples the medium model stopped marking a changed
number, role or schedule as a contradiction (55 of 70 on 22 November 2026,
against 70 of 70 for the single prompt). A
pin change that edits that prompt needs the same edit here and a fresh
``scripts/evaluate_edge_dedup.py`` measurement. The seam rests on three
upstream facts, each asserted by the tests: ``edge_operations`` reads the
prompt through its module global ``prompt_library`` at call time, passes
``prompt_name="dedupe_edges.resolve_edge"`` by keyword on the unrouted
path, and builds the context keys ``existing_edges``,
``edge_invalidation_candidates`` and ``new_edge``.

A contradiction ends a stored fact, so no path here reports one on a single
judgement, which sometimes finds unrelated facts contradicted. Whatever answered an item, combined call or single call,
its ``contradicted_facts`` are kept only where one further call agrees: the
combined prompt for that item alone, on the medium model. The call is made
only for an item that declared a contradiction. Duplicates are not confirmed.

Measured on 23 November 2026 with ``scripts/evaluate_edge_dedup.py`` on
``edge-dedup-unrelated-v1.json`` (20 items whose candidates are unrelated
facts, restatements and six real contradictions), ten repeats: wrong
retirements were 7 without confirmation and 2 with it on the combined path,
and 9 and 0 on the single path; real contradictions missed were 6 and 4 of
60, and 0 and 0. The two figures of a pair come from separate runs. The
library's single prompt on the medium model was tried as the confirming call
first. With it wrong retirements were fewer as well, but it does not reliably
see a changed number, role or schedule: on ``edge-dedup-v1.json``, three
repeats, the confirmed runs missed 5 of 12 real contradictions and the
unconfirmed runs none, against 1 of 12 with the prompt used here. A pin
change that edits the combined prompt needs this measured again.

``install_edge_batching`` mutates a process global: it rebinds
``edge_operations.prompt_library`` to a proxy. Any test calling it with
``batch_size >= 2`` must restore that global afterwards, as the autouse
fixture in ``tests/projection/test_graphiti_edge_batch.py`` does.
"""

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from typing import Any

from graphiti_core.llm_client.config import ModelSize
from graphiti_core.prompts.models import Message
from graphiti_core.utils.maintenance import edge_operations
from pydantic import BaseModel, Field

from cairn.runtime.logging import LogEvent, SafeLogger

_LOGGER = logging.getLogger(__name__)

_GRAPHITI_CORE_VERSION = version("graphiti-core")
_GRAPHITI_EDGE_BATCH_COMPATIBILITY_VERSION = "0.31.2"


def _require_graphiti_edge_batch_compatibility() -> None:
    if _GRAPHITI_CORE_VERSION != _GRAPHITI_EDGE_BATCH_COMPATIBILITY_VERSION:
        raise RuntimeError("graphiti_edge_batch_compatibility_version")


class EdgeDuplicateItem(BaseModel):
    item: int = Field(..., description="The ITEM number this resolution answers.")
    duplicate_facts: list[int] = Field(
        ...,
        description="idx values of duplicate facts from this item's EXISTING FACTS only. Empty list if none.",
    )
    contradicted_facts: list[int] = Field(
        ...,
        description="idx values this item's NEW FACT contradicts, from either of its lists. Empty list if none.",
    )


class EdgeDuplicateBatch(BaseModel):
    resolutions: list[EdgeDuplicateItem] = Field(
        ..., description="Exactly one resolution per ITEM, in item order."
    )


def _batch_messages(contexts: list[dict[str, Any]]) -> list[Message]:
    blocks = []
    for index, context in enumerate(contexts):
        blocks.append(
            f"### ITEM {index}\n"
            f"<EXISTING FACTS>\n{context['existing_edges']}\n</EXISTING FACTS>\n"
            f"<FACT INVALIDATION CANDIDATES>\n{context['edge_invalidation_candidates']}\n"
            f"</FACT INVALIDATION CANDIDATES>\n"
            f"<NEW FACT>\n{context['new_edge']}\n</NEW FACT>"
        )
    body = "\n\n".join(blocks)
    return [
        Message(
            role="system",
            content="You are a fact deduplication assistant. "
            "NEVER mark facts as contradicted unless the new fact explicitly "
            "makes the old fact false.",
        ),
        Message(
            role="user",
            content=f"""
You are given {len(contexts)} independent ITEMs. Resolve each ITEM separately,
using ONLY that item's own lists — never compare facts across items. Return
exactly one resolution per ITEM, carrying its item number.

Within each ITEM, idx numbering is continuous across its two lists: its
EXISTING FACTS are indexed first, followed by its FACT INVALIDATION
CANDIDATES.

NEVER mark facts as duplicates if they have key differences, particularly
around numeric values, dates, or key qualifiers.

Only mark a fact as contradicted when the NEW FACT and the existing fact
cannot both be true. Do NOT treat additional activity, progress, status, or
project-update facts as contradictions of role, ownership, responsibility,
membership, or assignment facts. A person doing work on a project is
compatible with that person remaining responsible for, owning, leading, or
being the DRI for the project.

IMPORTANT constraints, per item:
- duplicate_facts: ONLY idx values from that item's EXISTING FACTS (NEVER
  include FACT INVALIDATION CANDIDATES)
- contradicted_facts: idx values from EITHER of that item's lists
- If the NEW FACT represents identical factual information as an EXISTING
  FACT, its idx belongs in duplicate_facts.
- A contradiction requires explicit evidence that the old fact stopped being
  true or was replaced, such as clear termination, replacement, transfer, or
  mutually exclusive current-state language. Do NOT infer contradiction from
  recency alone, episode dates, meeting dates, weekly snapshots, section
  headings such as "updates" or "status changes", or a new event involving
  the same entities.
- Do NOT mark a role/ownership/responsibility/assignment fact as contradicted
  merely because the NEW FACT describes work performed, updates shipped,
  documents created, progress made, blockers, next steps, or collaboration
  involving the same person and project.
- An EXISTING FACT can be both a duplicate AND contradicted only when the
  same assertion is restated with an explicit incompatible change.
- Empty lists when there are no duplicates or contradictions.

<EXAMPLE>
EXISTING FACT: idx=0, "Alice joined Acme Corp in 2020"
NEW FACT: "Alice joined Acme Corp in 2020"
Result: duplicate_facts=[0], contradicted_facts=[] (identical factual information)

EXISTING FACT: idx=1, "Alice works at Acme Corp as a software engineer"
NEW FACT: "Alice works at Acme Corp as a senior engineer"
Result: duplicate_facts=[], contradicted_facts=[1] (same relationship but updated title — contradiction, NOT a duplicate)

EXISTING FACT: idx=2, "Bob ran 5 miles on Tuesday"
NEW FACT: "Bob ran 3 miles on Wednesday"
Result: duplicate_facts=[], contradicted_facts=[] (different events on different days — neither duplicate nor contradiction)
</EXAMPLE>

{body}
""",
        ),
    ]


def _trusted_answers(
    parsed: EdgeDuplicateBatch, size: int
) -> dict[int, EdgeDuplicateItem]:
    """The combined answer keyed by item, or nothing when its numbering is wrong.

    An item number outside the batch, or one answered twice, means the
    model is not numbering items as asked (1-based, say), so no answer
    can be trusted to belong to the item it names. So does an answer
    without item 0: 1-based numbering that also dropped its last item
    would otherwise pass. Every item is then asked again on its own.
    """
    answers: dict[int, EdgeDuplicateItem] = {}
    for resolution in parsed.resolutions:
        if not 0 <= resolution.item < size or resolution.item in answers:
            return {}
        answers[resolution.item] = resolution
    if 0 not in answers:
        return {}
    return answers


def _cancel_task(task: asyncio.Task[Any], _: asyncio.Future[Any]) -> None:
    task.cancel()


def _settle_abandoned(
    batch: list[tuple[dict[str, Any], asyncio.Future[dict[str, Any]], int | None]],
    task: asyncio.Task[None],
) -> None:
    """Fail every waiter a finished batch task left without an answer.

    ``_run`` settles its waiters itself wherever it can. It cannot when the
    task is cancelled before its first step, because the coroutine then never
    runs, nor when it raises outside its own handlers. Without this a waiter
    would wait until its caller's deadline.
    """
    if task.cancelled():
        error: BaseException | None = None
    else:
        error = task.exception() or RuntimeError("edge batch ended unanswered")
    for _, future, _ in batch:
        if future.done():
            continue
        if error is None:
            future.cancel()
        else:
            future.set_exception(error)


def _still_wanted(waiter: asyncio.Future[Any] | None) -> None:
    """Stop before a provider call whose waiter has already gone."""
    if waiter is not None and waiter.done():
        raise asyncio.CancelledError


async def _single_resolve(
    original_call: Any, context: dict[str, Any], max_tokens: int | None
) -> dict[str, Any]:
    """One un-batched resolve_edge call, exactly as graphiti would issue it."""
    # Deliberately the UNPROXIED prompt_library — _install_prompt_proxy only
    # ever rebinds edge_operations.prompt_library, never this one. That is
    # what keeps these messages free of cairn_edge_context, which is one of
    # the two independent guards stopping this single-item call from
    # re-entering routed. Do not "fix" this to use the proxied library.
    from graphiti_core.prompts import prompt_library
    from graphiti_core.prompts.dedupe_edges import EdgeDuplicate

    result: dict[str, Any] = await original_call(
        list(prompt_library.dedupe_edges.resolve_edge(context)),
        response_model=EdgeDuplicate,
        max_tokens=max_tokens,
        model_size=ModelSize.small,
        group_id=None,
        prompt_name="dedupe_edges.resolve_edge",
    )
    return result


class EdgeBatcher:
    """Coalesce concurrent resolve_edge calls into combined provider calls.

    Single-event-loop by design: Cairn's graphiti adapter owns one loop
    and every resolve_edge call awaits on it. A call arriving on a
    different loop is served individually rather than batched.
    """

    def __init__(
        self,
        original_call: Any,
        *,
        batch_size: int,
        linger_seconds: float,
        max_facts: int,
        logger: SafeLogger | None = None,
        confirm_contradictions: bool = True,
        combined_call: Any = None,
    ) -> None:
        self._original_call = original_call
        # The call for several items in one answer. It may differ from
        # ``original_call`` only in provider settings; an item asked on its
        # own, and a confirmation, always go through ``original_call``.
        self._combined_call = combined_call or original_call
        # Off only for measurement: the evaluator compares both.
        self._confirm_contradictions = confirm_contradictions
        self._batch_size = batch_size
        self._linger_seconds = linger_seconds
        self._max_facts = max_facts
        self._logger = logger
        self._pending: list[
            tuple[dict[str, Any], asyncio.Future[dict[str, Any]], int | None]
        ] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        # Strong references: asyncio holds only a weak reference to a
        # task, so an unanchored task can be garbage-collected mid-await.
        self._inflight: set[asyncio.Task[None]] = set()

    def _candidate_count(self, context: dict[str, Any]) -> int:
        return len(context.get("existing_edges") or []) + len(
            context.get("edge_invalidation_candidates") or []
        )

    async def submit(
        self, context: dict[str, Any], max_tokens: int | None
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        if loop is not self._loop:
            return await self._single_confirmed(context, max_tokens)
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending.append((context, future, max_tokens))
        pending_facts = sum(self._candidate_count(c) for c, _, _ in self._pending)
        if len(self._pending) >= self._batch_size or pending_facts >= self._max_facts:
            self._flush()
        elif self._timer is None:
            self._timer = loop.call_later(self._linger_seconds, self._flush)
        try:
            return await future
        except asyncio.CancelledError:
            # GraphitiIndex._call cancels this await on timeout and at
            # shutdown. Drop the entry: a later flush must not issue a
            # provider call for a request already declared quiescent.
            # A no-op if the entry was already sliced into a batch.
            self._pending = [item for item in self._pending if item[1] is not future]
            raise

    def _flush(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        # Cancellation reaches submit() only when its task next runs,
        # which can be after this flush; without this, a dead entry
        # would still be sliced into a live provider call.
        self._pending = [item for item in self._pending if not item[1].done()]
        if not self._pending:
            return
        batch, self._pending = (
            self._pending[: self._batch_size],
            self._pending[self._batch_size :],
        )
        assert self._loop is not None
        task = self._loop.create_task(self._run(batch))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        task.add_done_callback(functools.partial(_settle_abandoned, batch))
        if self._pending:
            self._timer = self._loop.call_later(self._linger_seconds, self._flush)

    async def _run(
        self,
        batch: list[tuple[dict[str, Any], asyncio.Future[dict[str, Any]], int | None]],
    ) -> None:
        contexts = [context for context, _, _ in batch]
        # max_tokens caps the response, and one combined response covers
        # every item, so the batch needs at least the largest budget any
        # single item asked for — taking one item's value could truncate
        # the answer for the rest. Graphiti 0.31.2 never passes one
        # (edge_operations.py:986-995), so today this always folds to None.
        budgets = [tokens for _, _, tokens in batch if tokens is not None]
        max_tokens = max(budgets) if budgets else None
        if len(batch) == 1:
            # Through the same waiter-aware path as every other single
            # call, so a cancelled waiter cancels its calls.
            await self._resolve_singly(
                [
                    (
                        batch[0][1],
                        self._single_confirmed(contexts[0], max_tokens, batch[0][1]),
                    )
                ]
            )
            return
        try:
            response = await self._combined_call(
                _batch_messages(contexts),
                response_model=EdgeDuplicateBatch,
                max_tokens=max_tokens,
                model_size=ModelSize.medium,
                group_id=None,
                prompt_name="dedupe_edges.resolve_edge_batch",
            )
            parsed = EdgeDuplicateBatch(**response)
        except BaseException as error:
            for _, future, _ in batch:
                if not future.done():
                    future.set_exception(error)
            # Anything that is not a normal Exception (CancelledError,
            # KeyboardInterrupt, SystemExit, ...) must still propagate
            # out of this task per asyncio convention; the waiters
            # above are already unblocked with the same exception,
            # satisfying "every waiter fails" regardless.
            if not isinstance(error, Exception):
                raise
            return
        # The success-path witness. Every failure mode of this seam
        # degrades to un-batched single calls, which look exactly like a
        # healthy un-installed client; without this line an inert
        # batcher is indistinguishable from a working one. `pending` is
        # the backlog that accumulated while this call was outstanding.
        _LOGGER.debug(
            "edge_batch_combined size=%d pending=%d", len(batch), len(self._pending)
        )
        answers = _trusted_answers(parsed, len(batch))
        # Each entry is a waiter and the call that will answer it.
        singly: list[tuple[asyncio.Future[dict[str, Any]], Any]] = []
        for index, item in enumerate(batch):
            resolution = answers.get(index)
            if resolution is None:
                # Content-free witness, then the item is asked again on
                # its own below. `answered` distinguishes "the model
                # dropped one item" from "the model numbered the items
                # wrongly and no answer was trusted" — those look
                # identical without it.
                if self._logger is not None:
                    self._logger.emit(
                        LogEvent.EDGE_BATCH_ITEM_MISSING,
                        transport=None,
                        level=logging.WARNING,
                        item=index,
                        size=len(batch),
                        answered=len(parsed.resolutions),
                    )
                singly.append(
                    (item[1], self._single_confirmed(item[0], item[2], item[1]))
                )
                continue
            answer = {
                "duplicate_facts": resolution.duplicate_facts,
                "contradicted_facts": resolution.contradicted_facts,
            }
            if self._confirm_contradictions and resolution.contradicted_facts:
                singly.append(
                    (item[1], self._confirmed(item[0], answer, item[2], item[1]))
                )
            elif not item[1].done():
                item[1].set_result(answer)
        if singly:
            await self._resolve_singly(singly)

    async def _single_confirmed(
        self,
        context: dict[str, Any],
        max_tokens: int | None,
        waiter: asyncio.Future[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """The un-batched question graphiti would have asked, on the small
        model, with any contradiction it declares confirmed."""
        _still_wanted(waiter)
        answer = await _single_resolve(self._original_call, context, max_tokens)
        return await self._confirmed(context, answer, max_tokens, waiter)

    async def _confirmed(
        self,
        context: dict[str, Any],
        answer: dict[str, Any],
        max_tokens: int | None,
        waiter: asyncio.Future[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """``answer`` with only the contradictions a second judgement shares.

        No call is made for an answer that declares none. A confirming call
        that fails fails the item, as any resolve_edge call would. One whose
        answer cannot be trusted to be about this item agrees with nothing.

        ``waiter`` is the future this answer is for, when there is one. Its
        cancellation cancels this task through a scheduled callback, which
        can run after this task's next step, so each call here first checks
        the waiter itself.
        """
        declared = answer.get("contradicted_facts") or []
        if not self._confirm_contradictions or not declared:
            return answer
        _still_wanted(waiter)
        response = await self._original_call(
            _batch_messages([context]),
            response_model=EdgeDuplicateBatch,
            max_tokens=max_tokens,
            model_size=ModelSize.medium,
            group_id=None,
            prompt_name="dedupe_edges.resolve_edge_batch",
        )
        second = _trusted_answers(EdgeDuplicateBatch(**response), 1).get(0)
        if second is None and self._logger is not None:
            # No judgement to agree with, so nothing is retired; the same
            # content-free witness as for an item a combined answer left out.
            self._logger.emit(
                LogEvent.EDGE_BATCH_ITEM_MISSING,
                transport=None,
                level=logging.WARNING,
                item=0,
                size=1,
                answered=len(response.get("resolutions") or []),
            )
        agreed = set(second.contradicted_facts) if second is not None else set()
        kept = [idx for idx in declared if idx in agreed]
        # Content-free witness of how often the second judgement disagrees.
        _LOGGER.debug(
            "edge_contradiction_confirmation declared=%d kept=%d",
            len(declared),
            len(kept),
        )
        return {**answer, "contradicted_facts": kept}

    async def _resolve_singly(
        self,
        entries: list[tuple[asyncio.Future[dict[str, Any]], Any]],
    ) -> None:
        """Answer each waiter with its own call.

        These are the items the combined answer left out, each asked the
        un-batched question, and the items whose contradictions need
        confirming. A failed call fails only its own waiter, as it would
        without batching; the other items are already settled.
        """
        # A waiter cancelled while the combined call was out (a timeout or
        # shutdown in GraphitiIndex._call) needs no answer, so no call.
        live = []
        for future, call in entries:
            if future.done():
                call.close()
            else:
                live.append((future, call))
        tasks = []
        for future, call in live:
            task = asyncio.ensure_future(call)
            # The same holds once the call is out: cancel it with its
            # waiter, leaving the other items' calls running.
            future.add_done_callback(functools.partial(_cancel_task, task))
            tasks.append(task)
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException as error:
            # Only this task's own cancellation reaches here; gather has
            # already cancelled the single calls. Unblock their waiters.
            for future, _ in live:
                if not future.done():
                    future.set_exception(error)
            if not isinstance(error, Exception):
                raise
            return
        for (future, _), result in zip(live, results, strict=True):
            if future.done():
                continue
            if isinstance(result, asyncio.CancelledError):
                future.cancel()
            elif isinstance(result, BaseException):
                future.set_exception(result)
            else:
                future.set_result(result)


class _ContextMessages(list[Message]):
    """The rendered messages, carrying the structured context they came from."""

    cairn_edge_context: dict[str, Any]


class _DedupeSectionProxy:
    def __init__(self, real: Any) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def resolve_edge(self, context: dict[str, Any]) -> _ContextMessages:
        messages = _ContextMessages(self._real.resolve_edge(context))
        messages.cairn_edge_context = context
        return messages


class _PromptLibraryProxy:
    def __init__(self, real: Any) -> None:
        self._real = real
        self._dedupe = _DedupeSectionProxy(real.dedupe_edges)

    def __getattr__(self, name: str) -> Any:
        if name == "dedupe_edges":
            return self._dedupe
        return getattr(self._real, name)


def _install_prompt_proxy() -> None:
    # edge_operations doesn't list prompt_library in an __all__, so a
    # dotted attribute expression on it is flagged under mypy's
    # --no-implicit-reexport; an Any-typed alias reaches the same
    # module global honestly, as the deliberate cross-module
    # monkeypatch it is.
    module: Any = edge_operations
    if not isinstance(module.prompt_library, _PromptLibraryProxy):
        module.prompt_library = _PromptLibraryProxy(module.prompt_library)


def install_edge_batching(
    llm_client: Any,
    *,
    batch_size: int,
    linger_ms: int,
    max_facts: int,
    logger: SafeLogger | None = None,
    combined_call: Any = None,
) -> EdgeBatcher:
    """Route graphiti's resolve_edge calls through one ``EdgeBatcher``.

    A batch size of 1 combines nothing, and is installed all the same: each
    item is then asked on its own, as graphiti would have asked it, and a
    contradiction it declares is confirmed like any other.
    """
    # A second install on an already-wrapped client would otherwise capture
    # the first routed() as its "original", chaining wrappers rather than
    # sharing one batcher. The tag set on the wrapper below lets a repeat
    # call recognise that and hand back the existing batcher instead.
    existing: EdgeBatcher | None = getattr(
        llm_client.generate_response, "_cairn_edge_batcher", None
    )
    if existing is not None:
        return existing
    _require_graphiti_edge_batch_compatibility()
    _install_prompt_proxy()
    original_call: Callable[..., Awaitable[dict[str, Any]]] = (
        llm_client.generate_response
    )
    batcher = EdgeBatcher(
        original_call,
        batch_size=batch_size,
        linger_seconds=linger_ms / 1000,
        max_facts=max_facts,
        logger=logger,
        combined_call=combined_call,
    )

    warned_context_missing = False

    async def routed(
        messages: Any,
        response_model: Any = None,
        max_tokens: int | None = None,
        model_size: ModelSize = ModelSize.medium,
        group_id: str | None = None,
        prompt_name: str | None = None,
        **keywords: Any,
    ) -> dict[str, Any]:
        nonlocal warned_context_missing
        context = getattr(messages, "cairn_edge_context", None)
        if prompt_name == "dedupe_edges.resolve_edge":
            if context is not None:
                return await batcher.submit(context, max_tokens)
            # Cannot happen in a healthy install: the prompt proxy
            # attaches the context, and _single_resolve's un-batched
            # call bypasses this wrapper entirely via the captured
            # original. Reaching here means the proxy is not in place,
            # so batching is silently inert. A standing condition, not
            # a per-call event — warn once per install.
            if not warned_context_missing:
                warned_context_missing = True
                _LOGGER.warning(
                    "edge_batch_context_missing prompt_name=%s", prompt_name
                )
        return await original_call(
            messages,
            response_model,
            max_tokens,
            model_size,
            group_id,
            prompt_name,
            **keywords,
        )

    llm_client.generate_response = routed
    llm_client.generate_response._cairn_edge_batcher = batcher
    return batcher


__all__ = ["EdgeBatcher", "install_edge_batching"]
