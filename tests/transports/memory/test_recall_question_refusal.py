"""recall and a first recall-page refuse a question-shaped query unless the
caller sets as_given. The refusal comes after authentication and before the
query is used: it reads no fact, embeds and screens nothing, and appends the
same safe denial event as a wire refusal."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import anyio
import pytest
from memory_support import SCOPE, Api, Instance, serve

from cairn.authority.memory import CairnMemory
from cairn.authority.memory_page_types import QUESTION_MESSAGE, QUESTION_REMEDY
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.transports.memory import dispatch as dispatch_module
from cairn.transports.memory import translation
from cairn.transports.memory.dispatch import MemoryDispatch
from cairn.transports.memory.translation import QuestionShapedQuery

SENTINEL = "Zebrasentinel"
QUESTION = f"What port does the {SENTINEL} collector bind"
STATEMENT = "The Quartz collector uses port 8123."
# Every word of the question: none may appear in a refusal.
QUESTION_WORDS = ("port", SENTINEL, "collector", "bind")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _audit_rows(instance: Instance) -> list[tuple[str, str, str, str]]:
    with instance.write() as connection:
        rows = connection.execute(
            "SELECT action_code, outcome, reason_code, canonical_event "
            # In the order written: by the writing transaction (requests here
            # are served one at a time, so transaction ids follow commit
            # order), then by the row's place in the append-only table.
            "FROM audit_events ORDER BY xmin::text::bigint, ctid"
        ).fetchall()
    return [
        (a, o, r, e if isinstance(e, str) else bytes(e).decode("utf-8"))
        for a, o, r, e in rows
    ]


def _expected_failure(failure: dict[str, Any]) -> None:
    assert set(failure) == {"code", "message", "retry", "correlation_id", "detail"}
    assert failure["code"] == "invalid_request"
    assert failure["retry"] == "never"
    assert failure["message"] == QUESTION_MESSAGE
    assert failure["detail"] == {
        "reason": "question_shaped_query",
        "remedy": QUESTION_REMEDY,
    }


def _forbid_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a refused question reached a read, screen or embed")

    for owner, name in (
        (CairnMemory, "recall"),
        (CairnMemory, "_semantic"),
        (CairnMemory, "_screen_text"),
        (CairnMemoryPages, "recall_page"),
        (CairnMemoryPages, "recall_continue"),
    ):
        monkeypatch.setattr(owner, name, forbidden)
    monkeypatch.setattr(dispatch_module, "screen_addressing", forbidden)


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_dispatch_refusal_touches_no_dependency(name: str) -> None:
    """Every collaborator is a recording mock: the refusal leaves each
    untouched, so dispatch reads, embeds (only memory and pages embed) and
    screens nothing; the transport alone appends the denial event."""
    parts = {
        key: Mock()
        for key in (
            "authority",
            "memory",
            "pages",
            "sessions",
            "proposals",
            "diagnostics",
            "transactions",
            "screen",
            "store",
        )
    }
    dispatch = MemoryDispatch(
        **parts,
        product_version="0",
        contract_digest="0",
        mcp_contract_digest="0",
        write_gate=anyio.Lock(),
    )
    with pytest.raises(QuestionShapedQuery):
        await dispatch.run(
            name, {"scope": SCOPE, "query": QUESTION}, Mock(), None, uuid4()
        )
    for key, part in parts.items():
        assert part.mock_calls == [], key


async def _send(
    http: Any, transport: str, name: str, body: dict[str, Any], token: str | None
) -> tuple[str, dict[str, Any], int]:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    if transport == "rest":
        response = await http.post(f"/memory/v2/{name}", json=body, headers=headers)
        return response.text, response.json(), response.status_code
    response = await http.post(
        "/memory/v2/mcp",
        headers={**headers, "Accept": "application/json"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": body},
        },
    )
    if response.status_code != 200:
        return response.text, response.json(), response.status_code
    frame = response.json()
    assert frame["result"]["isError"] is True
    assert frame["result"].get("structuredContent") is None
    return (
        response.text,
        json.loads(frame["result"]["content"][0]["text"]),
        response.status_code,
    )


def _request_records(captured: str) -> list[dict[str, Any]]:
    return [
        document
        for line in captured.splitlines()
        if line.startswith("{")
        and (document := json.loads(line)).get("event") == "request_completed"
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_question_is_refused_audited_and_logged_without_the_query(
    tmp_path: Path,
    transport: str,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        await Api(http, token, transport).remember(STATEMENT)
        # An ordinary wire refusal of the same operation, for the event shape.
        await _send(
            http, transport, name, {"scope": SCOPE, "query": "x", "bogus": 1}, token
        )
        before = _audit_rows(instance)
        capsys.readouterr()
        with monkeypatch.context() as patch:
            _forbid_reads(patch)
            text, document, status = await _send(
                http, transport, name, {"scope": SCOPE, "query": QUESTION}, token
            )
        captured = capsys.readouterr()
        after = _audit_rows(instance)
    if transport == "rest":
        assert status == 400
    _expected_failure(document["failure"])
    for word in QUESTION_WORDS:
        assert word not in text, word
    # Exactly one event, the same shape as the wire refusal's.
    assert after[: len(before)] == before
    (added,) = after[len(before) :]
    wire = before[-1]
    assert added[:3] == wire[:3] == (f"memory-{name}", "deny", "invalid_request")
    event, wire_event = json.loads(added[3]), json.loads(wire[3])
    assert set(event) == set(wire_event)
    assert event["correlation_id"] == document["failure"]["correlation_id"]
    assert SENTINEL not in added[3]
    # One closed request_completed record, and no log line carries the query.
    records = _request_records(captured.err)
    assert [r["outcome_code"] for r in records] == ["invalid_request"]
    assert records[0]["operation"] == "memory_" + name.replace("-", "_")
    assert SENTINEL not in captured.err + captured.out


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_authentication_takes_precedence_over_the_question_check(
    tmp_path: Path, transport: str, name: str
) -> None:
    instance = Instance(tmp_path)
    instance.add_actor()
    async with serve(instance) as http:
        text, document, status = await _send(
            http, transport, name, {"scope": SCOPE, "query": QUESTION}, None
        )
    assert status == 401
    assert "question_shaped_query" not in text
    assert SENTINEL not in text
    assert document["failure"]["code"] == "authentication_failed"


async def _recall_both_ways(
    tmp_path: Path, transport: str, name: str, query: str, monkeypatch: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The packet with as_given true, and the packet the server gave before
    the rule (detector disabled), for the same stored facts and clock."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        await api.remember(STATEMENT)
        await api.remember("The nightly backup runs at two.")
        given = await api.call(name, {"scope": SCOPE, "query": query, "as_given": True})
        with monkeypatch.context() as patch:
            patch.setattr(translation, "question_shaped", lambda _query: False)
            plain = await api.call(name, {"scope": SCOPE, "query": query})
    return given, plain


def _stable(packet: dict[str, Any]) -> dict[str, Any]:
    # A page carries its own snapshot cursor and timestamps.
    return {
        key: value
        for key, value in packet.items()
        if key not in {"next_cursor", "snapshot_created_at", "snapshot_expires_at"}
    }


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_as_given_returns_what_the_server_returned_before(
    tmp_path: Path, transport: str, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    given, plain = await _recall_both_ways(
        tmp_path, transport, name, QUESTION, monkeypatch
    )
    assert "failure" not in given, given
    assert given["hits"]
    assert _stable(given) == _stable(plain)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_statement_is_unaffected_with_and_without_as_given(
    tmp_path: Path, transport: str, name: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        await api.remember(STATEMENT)
        results = [
            await api.call(name, {"scope": SCOPE, "query": STATEMENT, **extra})
            for extra in ({}, {"as_given": False}, {"as_given": True})
        ]
    assert all("failure" not in result for result in results), results
    assert results[0]["hits"]
    assert _stable(results[0]) == _stable(results[1]) == _stable(results[2])


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_continuation_skips_the_check_and_refuses_any_as_given(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for index in range(3):
            await api.remember(f"Quartz collector note {index}")
        first = await api.call(
            "recall-page",
            {
                "scope": SCOPE,
                "query": "Which Quartz collector note?",
                "as_given": True,
                "limit": 1,
            },
        )
        cursor = first["next_cursor"]
        assert cursor is not None
        extras = [
            await api.call(
                "recall-page", {"scope": SCOPE, "cursor": cursor, "as_given": value}
            )
            for value in (True, False, None, 1, "true")
        ]
        rest = await api.call(
            "recall-page", {"scope": SCOPE, "cursor": cursor, "limit": 1}
        )
    # The existing rule for fields a continuation may not carry, whatever the
    # value's type: presence is checked before the boolean.
    for extra in extras:
        assert extra["failure"]["code"] == "invalid_request", extra
        assert extra["failure"]["detail"]["rule"] == "unknown_field", extra
        assert extra["failure"]["detail"]["field_path"] == "as_given"
    assert "failure" not in rest and len(rest["hits"]) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_as_given_null_and_non_boolean_are_wire_refusals(
    tmp_path: Path, transport: str, name: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        refusals = [
            await api.call(name, {"scope": SCOPE, "query": STATEMENT, "as_given": v})
            for v in (None, "true", 1)
        ]
    for refused in refusals:
        assert refused["failure"]["code"] == "invalid_request"
        assert refused["failure"]["detail"]["field_path"] == "as_given"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_suggest_is_never_refused_for_question_shapes(
    tmp_path: Path, transport: str
) -> None:
    """suggest builds recall queries from stored bodies and its observation,
    inside the authority: the transport rule never sees them."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        first = (await api.remember("What port does the build use?"))["result"][
            "fact_ids"
        ][0]
        await api.remember("What port does the build use?")
        context = {
            "scope": SCOPE,
            "expected_instance_id": str(instance.config.instance_id),
        }
        by_fact = await api.call("suggest", {**context, "fact_ids": [first]})
        by_observation = await api.call(
            "suggest", {**context, "observation": "How does the build pick a port?"}
        )
    assert "items" in by_fact, by_fact
    assert any(item["kind"] == "exact_duplicate" for item in by_fact["items"])
    assert "items" in by_observation, by_observation


def _fingerprint(row: tuple[str, str, str, str]) -> str:
    value = json.loads(row[3])["safe_request_fingerprint"]
    assert isinstance(value, str) and len(value) == 64
    return value


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["recall", "recall-page"])
async def test_question_fingerprint_is_the_wire_refusal_fingerprint(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical request data gives the same fingerprint on the question
    branch and on an ordinary wire refusal; like the wire fingerprint it
    covers the whole request and its transport, not only the query."""
    from cairn.transports.v1.parsing import WireRejection
    from cairn.transports.v1.wire import RULE_INVALID_VALUE

    def wire_refusal(query: str, as_given: bool) -> None:
        raise WireRejection(400, RULE_INVALID_VALUE, "query")

    other_scope = {"realm": SCOPE["realm"], "segments": []}
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    body = {"scope": SCOPE, "query": QUESTION}
    prints: dict[tuple[str, str], str] = {}
    async with serve(instance) as http:
        for transport in ("rest", "mcp"):
            for branch, scope in (
                ("question", SCOPE),
                ("wire", SCOPE),
                ("other-scope", other_scope),
            ):
                count = len(_audit_rows(instance))
                with monkeypatch.context() as patch:
                    if branch == "wire":
                        patch.setattr(translation, "_refuse_question", wire_refusal)
                    _, document, _ = await _send(
                        http, transport, name, {**body, "scope": scope}, token
                    )
                rows = _audit_rows(instance)
                (row,) = rows[count:]
                assert row[:3] == (f"memory-{name}", "deny", "invalid_request")
                detail = document["failure"]["detail"]
                assert detail.get("reason") == (
                    None if branch == "wire" else "question_shaped_query"
                ), document
                prints[(transport, branch)] = _fingerprint(row)
    for transport in ("rest", "mcp"):
        assert prints[(transport, "question")] == prints[(transport, "wire")]
        assert prints[(transport, "question")] != prints[(transport, "other-scope")]
    assert prints[("rest", "question")] != prints[("mcp", "question")]
    assert len(set(prints.values())) == 4


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["recall", "recall-page"])
@pytest.mark.parametrize("fault", ["contention", "error"])
async def test_question_refusal_fails_closed_like_a_wire_refusal(
    tmp_path: Path,
    transport: str,
    name: str,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the denial event cannot be appended, the question branch gives
    the same closed failure as an ordinary wire refusal, with neither the
    refusal text nor the injected error text."""
    from cairn.catalogue.transactions import CatalogueContention, CatalogueTransactions

    injected = "injected-append-fault"

    def broken_append(self: object, draft: object) -> None:
        if fault == "contention":
            raise CatalogueContention(injected)
        raise RuntimeError(injected)

    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    results = []
    async with serve(instance) as http:
        with monkeypatch.context() as patch:
            patch.setattr(CatalogueTransactions, "append_audit", broken_append)
            for body in (
                {"scope": SCOPE, "query": QUESTION},
                {"scope": SCOPE, "query": QUESTION, "bogus": 1},
            ):
                results.append(await _send(http, transport, name, body, token))
    (question_text, question, question_status), (wire_text, wire, wire_status) = results
    assert question_status == wire_status
    assert {k: v for k, v in question["failure"].items() if k != "correlation_id"} == {
        k: v for k, v in wire["failure"].items() if k != "correlation_id"
    }
    assert question["failure"]["code"] != "invalid_request"
    for text in (question_text, wire_text):
        for forbidden in (injected, QUESTION_MESSAGE, QUESTION_REMEDY, SENTINEL):
            assert forbidden not in text
