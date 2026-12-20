"""remember with ``supersedes`` over both memory transports: one call saves the
replacement and corrects the old fact; recall drops the old fact and marks the
new one; a refusal stores nothing and looks like correct's."""

import json
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
import pytest
from memory_support import REALM, REPO, SCOPE, Api, Instance, serve

from cairn.authority import memory, memory_pages
from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.client.memory import MemoryClient
from cairn.transports.mcp.mount import MOUNT_PATH


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _events_of(instance: Instance, correlation_id: str) -> list[dict[str, Any]]:
    """Every audit event of the request ``correlation_id``."""
    events = [
        json.loads(raw)
        for (raw,) in instance.rows("SELECT canonical_event FROM audit_events")
    ]
    return [event for event in events if event.get("correlation_id") == correlation_id]


def _facts(body: str, **extra: Any) -> dict[str, Any]:
    return {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": body, **extra}],
    }


async def _read_audit(
    http: httpx.AsyncClient, token: str, transport: str, prefix: list[dict[str, str]]
) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    arguments = {"realm_id": REALM, "scope_prefix": prefix, "limit": 100}
    if transport == "rest":
        response = await http.post(
            "/v1/read-audit-events", headers=headers, json=arguments
        )
        assert response.status_code == 200
        page = response.json()
    else:
        response = await http.post(
            MOUNT_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "read-audit-events", "arguments": arguments},
            },
        )
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["isError"] is False
        page = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == page
    assert page["next_after_sequence"] is None
    events: list[dict[str, Any]] = page["events"]
    return events


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_child_audit_reader_sees_affected_ids_for_returned_ancestor_bodies(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, memory_token = instance.add_actor(segments=[])
    _, child_token = instance.add_actor(operations=["audit-read"])
    root = {"realm": REALM, "segments": []}
    async with serve(instance) as http:
        writer = Api(http, memory_token)
        saved = await writer.remember("Root fact about the pier.", scope=root)
        (ancestor,) = saved["result"]["fact_ids"]
        recalled = await writer.call("recall", {"scope": SCOPE, "query": "pier"})
        assert [hit["fact_id"] for hit in recalled["hits"]] == [ancestor]
        (event,) = await _read_audit(http, child_token, transport, [REPO])
    assert event["schema"] == "cairn.audit/v1"
    assert event["requested_scope"]["segments"] == [
        {"kind": REPO["kind"], "id": REPO["identifier"]}
    ]
    assert event["affected_fact_ids"] == [ancestor]
    assert "referenced_fact_ids" not in event


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_mixed_audit_page_gives_both_auditors_the_same_ancestor_ids(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, memory_token = instance.add_actor(segments=[])
    _, child_token = instance.add_actor(operations=["audit-read"])
    _, root_token = instance.add_actor(operations=["audit-read"], segments=[])
    root = {"realm": REALM, "segments": []}
    query = {"scope": SCOPE, "query": "pier"}
    async with serve(instance) as http:
        writer = Api(http, memory_token)
        (old,) = (await writer.remember("Old pier note.", scope=root))["result"][
            "fact_ids"
        ]
        recalled = await writer.call("recall", query)
        assert [hit["fact_id"] for hit in recalled["hits"]] == [old]
        (replacement,) = (await writer.remember("Current pier note.", scope=root))[
            "result"
        ]["fact_ids"]
        correction = await writer.call(
            "correct",
            {
                "scope": root,
                "fact_ids": [old],
                "superseded_by": replacement,
                "reason": "The pier note is out of date.",
            },
            key=str(uuid4()),
        )
        assert correction["outcome"] == "committed"
        recalled = await writer.call("recall", query)
        (hit,) = recalled["hits"]
        assert hit["fact_id"] == replacement and hit["supersedes"] == [old]
        child = await _read_audit(http, child_token, transport, [REPO])
        root_events = await _read_audit(http, root_token, transport, [])

    v1, v2 = child
    assert [event["schema"] for event in child] == ["cairn.audit/v1", "cairn.audit/v2"]
    assert v1["affected_fact_ids"] == [old] and "referenced_fact_ids" not in v1
    assert v2["affected_fact_ids"] == [replacement]
    assert v2["referenced_fact_ids"] == [old]
    assert v1["requested_scope"] == v2["requested_scope"]
    assert [
        event
        for event in root_events
        if event["event_id"] in {v1["event_id"], v2["event_id"]}
    ] == child
    assert any(event["action_code"] == "invalidate" for event in root_events)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    "committed", [False, True], ids=["absent-key", "committed-key"]
)
async def test_changed_body_cannot_probe_a_superseding_key_after_retrieve_revocation(
    tmp_path: Path, transport: str, committed: bool
) -> None:
    instance = Instance(tmp_path)
    principal, token = instance.add_actor(operations=["ingest"])
    retrieve = str(uuid4())
    with instance.write() as con:
        con.execute(
            "INSERT INTO grants SELECT ?, principal_id, realm_id, scope_segments, "
            """'["retrieve"]', read_clearance, write_classifications, """
            "delegable_operations, issued_by, expires_at, created_at FROM grants "
            "WHERE principal_id = ?",
            (retrieve, str(principal)),
        )
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        (old,) = (await api.remember("Stale note."))["result"]["fact_ids"]
        changed = _facts("A different replacement.", supersedes=[old])
        if committed:
            saved = await api.call(
                "remember", _facts("First replacement.", supersedes=[old]), key=key
            )
            assert saved["outcome"] == "committed"
            conflict = await api.call("remember", changed, key=key)
            assert conflict["failure"]["code"] == "idempotency_conflict"
        with instance.write() as con:
            con.execute(
                "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)",
                (
                    retrieve,
                    canonical_timestamp(instance.clock()),
                    str(principal),
                    "superseded",
                ),
            )
        denied = await api.call("remember", changed, key=key)
        assert denied["failure"]["code"] == "authorisation_denied"
        assert (await api.remember("Ingest is still live."))["outcome"] == "committed"
    (event,) = _events_of(instance, denied["failure"]["correlation_id"])
    assert (event["chain_kind"], event["action_code"], event["reason_code"]) == (
        "instance",
        "invalidate",
        "scoped_correction_denied",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_one_call_replaces_a_stale_note(tmp_path: Path, transport: str) -> None:
    instance = Instance(tmp_path)
    _, spike_token = instance.add_actor(
        operations=["ingest", "retrieve"], label="spike"
    )
    _, val_token = instance.add_actor(operations=["ingest", "retrieve"], label="val")
    async with serve(instance) as http:
        spike = Api(http, spike_token, transport)
        val = Api(http, val_token, transport)
        stale = (await spike.remember("Progress: merged, not yet deployed."))["result"][
            "fact_ids"
        ][0]
        theirs = (await val.remember("Val's note: deployed to staging."))["result"][
            "fact_ids"
        ][0]

        # Val's fact is not Spike's to supersede, and an unknown identity is
        # refused alike: nothing is saved by either call.
        for named in (theirs, str(uuid4())):
            denied = await spike.call(
                "remember",
                _facts("Progress: merged and deployed.", supersedes=[named]),
                key=str(uuid4()),
            )
            assert denied["failure"]["code"] == "authorisation_denied"
            assert "detail" not in denied["failure"]

        key = str(uuid4())
        body = _facts("Progress: merged and deployed.", supersedes=[stale])
        saved = await spike.call("remember", body, key=key)
        assert saved["outcome"] == "committed"
        (current,) = saved["result"]["fact_ids"]
        assert saved["result"]["supersessions"] == [
            {"fact_id": current, "supersedes": [stale]}
        ]
        replayed = await spike.call("remember", body, key=key)
        assert replayed["outcome"] == "replayed"
        assert replayed["result"] == saved["result"]

        recalled = await val.call(
            "recall",
            {"scope": SCOPE, "query": "deployed", "trust_filters": ["candidate"]},
        )
        hits = {hit["fact_id"]: hit for hit in recalled["hits"]}
        assert stale not in hits
        assert hits[current]["supersedes"] == [stale]
        assert "supersedes" not in hits[theirs]
        history = await val.call("history", {"scope": SCOPE, "fact_id": current})
        assert {(c["fact_id"], c["superseded_by"]) for c in history["corrections"]} == {
            (stale, current)
        }

        plain = await spike.remember("A note that replaces nothing.")
        assert "supersessions" not in plain["result"]


@pytest.mark.anyio
@pytest.mark.parametrize("write_transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    "server_emits_supersedes",
    [
        pytest.param(False, id="client-first-accepts-legacy-hits"),
        pytest.param(True, id="server-upgrade-accepts-hits-with-predecessors"),
    ],
)
async def test_upgraded_client_reads_ordinary_correct_data_at_each_rollout_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_transport: str,
    server_emits_supersedes: bool,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    query = "Quartz build uses port 8123."
    async with serve(instance) as http:
        writer = Api(http, token, write_transport)
        plain = await writer.remember("Quartz build uses port 8124.")
        assert plain["outcome"] == "committed"
        # On PostgreSQL a new remember carries its advice (the contract's
        # ``advice``): the fact was saved without questions.
        assert set(plain["result"]) == {
            "assertion_id",
            "fact_ids",
            "evidence_id",
            "advice",
        }
        (old,) = plain["result"]["fact_ids"]
        assert plain["result"]["advice"] == [
            {"fact_id": old, "codes": ["descriptors_absent"]}
        ]
        (replacement,) = (await writer.remember(query))["result"]["fact_ids"]
        corrected = await writer.call(
            "correct",
            {
                "scope": SCOPE,
                "fact_ids": [old],
                "superseded_by": replacement,
                "reason": "Corrected the port.",
            },
            key=str(uuid4()),
        )
        assert corrected["outcome"] == "committed"
        assert set(corrected["result"]) == {"fact_ids", "invalidated_at"}
        assert corrected["result"]["fact_ids"] == [old]
        for envelope in (plain, corrected):
            assert set(envelope) == {
                "outcome",
                "result",
                "audit_receipt",
                "mutation_receipt",
            }

        if not server_emits_supersedes:
            # Model the old server at the point before it budgets whole hits.
            # The ordinary correction and its history stay in the catalogue.
            monkeypatch.setattr(memory, "_superseded", lambda *args: {})
            monkeypatch.setattr(memory_pages, "_superseded", memory._superseded)

        reads = {"recall", "recall-page", "history", "suggest"}
        checked: set[str] = set()
        mcp = Api(http, token, "mcp")

        async def check_mcp_parity(response: httpx.Response) -> None:
            operation = response.request.url.path.rsplit("/", 1)[-1]
            if operation in reads:
                await response.aread()
                assert (
                    await mcp.call(operation, json.loads(response.request.content))
                    == response.json()
                ), operation
                checked.add(operation)

        http.event_hooks["response"].append(check_mcp_parity)
        http.headers["Authorization"] = f"Bearer {token}"
        client = MemoryClient(
            http,
            scope=Scope("acme", (ScopeSegment("repository", "cairn"),)),
            classification=Classification.INTERNAL,
            expected_instance_id=instance.config.instance_id,
        )
        recall = await client.recall(query)
        page = await client.recall_page(query)
        history = await client.history(UUID(replacement))
        suggest = await client.suggest(observation=query)
        corrections = history.data["corrections"]
        assert isinstance(corrections, tuple)
        (correction,) = corrections
        assert isinstance(correction, Mapping)
        assert (
            correction["fact_id"] == old and correction["superseded_by"] == replacement
        )
        (suggestion,) = suggest.items
        assert checked == reads
        for operation, facts in (
            ("recall", recall.data["hits"]),
            ("recall-page", page.data["hits"]),
            ("history", history.data["facts"]),
            ("suggest", suggestion["facts"]),
        ):
            assert isinstance(facts, tuple)
            (hit,) = [
                fact
                for fact in facts
                if isinstance(fact, Mapping) and fact["fact_id"] == replacement
            ]
            assert hit["body"] == query, operation
            if server_emits_supersedes:
                assert hit["supersedes"] == (old,), operation
            else:
                assert "supersedes" not in hit, operation


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_reason_without_supersedes_is_refused(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        refused = await Api(http, token, transport).call(
            "remember",
            _facts("A note.", supersede_reason="replaces nothing"),
            key=str(uuid4()),
        )
    assert refused["failure"]["code"] == "invalid_request"
    assert refused["failure"]["detail"]["field_path"] == "facts[0].supersede_reason"
    _assert_refusal(instance, refused, "invalid_supersedes", None)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    ("problem", "reason_code"),
    [
        ("duplicate", "duplicate_identity"),
        ("over-limit", "batch_too_large"),
        ("invalid-reason", "invalid_reason"),
        ("non-v4", "invalid_scope"),
    ],
)
async def test_superseding_remember_audits_item_shape_refusals_like_correct(
    tmp_path: Path, transport: str, problem: str, reason_code: str
) -> None:
    instance = Instance(tmp_path)
    # Neither operation needs standing to refuse a malformed correction.
    _, token = instance.add_actor(operations=[])
    targets = [str(uuid4())]
    reason = "This note is outdated."
    if problem == "duplicate":
        targets *= 2
    elif problem == "over-limit":
        targets = [str(uuid4()) for _ in range(101)]
    elif problem == "invalid-reason":
        reason = ""
    else:
        targets = [str(uuid5(NAMESPACE_URL, "cairn test fact"))]

    async with serve(instance) as http:
        api = Api(http, token, transport)
        correct = await api.call(
            "correct",
            {
                "scope": SCOPE,
                "fact_ids": targets,
                "superseded_by": str(uuid4()),
                "reason": reason,
            },
            key=str(uuid4()),
        )
        remember = await api.call(
            "remember",
            _facts("A replacement note.", supersedes=targets, supersede_reason=reason),
            key=str(uuid4()),
        )

    fingerprint = None if problem == "non-v4" else _fingerprint(targets)
    _assert_refusal(instance, correct, reason_code, fingerprint)
    _assert_refusal(instance, remember, reason_code, fingerprint)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("reason_code", ["duplicate_identity", "batch_too_large"])
async def test_superseding_remember_audits_combined_target_refusals(
    tmp_path: Path, transport: str, reason_code: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    if reason_code == "duplicate_identity":
        first = second = [str(uuid4())]
    else:
        first = [str(uuid4()) for _ in range(60)]
        second = [str(uuid4()) for _ in range(41)]

    async with serve(instance) as http:
        refused = await Api(http, token, transport).call(
            "remember",
            {
                "scope": SCOPE,
                "classification": "internal",
                "facts": [
                    {"body": "First note.", "supersedes": first},
                    {"body": "Second note.", "supersedes": second},
                ],
            },
            key=str(uuid4()),
        )

    _assert_refusal(instance, refused, reason_code, _fingerprint(first + second))


def _fingerprint(targets: list[str]) -> str:
    return sha256(json.dumps(targets, separators=(",", ":")).encode()).hexdigest()


def _assert_refusal(
    instance: Instance,
    response: dict[str, Any],
    reason: str,
    fingerprint: str | None,
) -> None:
    failure = response["failure"]
    assert failure["code"] == "invalid_request"
    (event,) = _events_of(instance, failure["correlation_id"])
    with instance.write() as connection:
        assert connection.execute("SELECT count(*) FROM facts").fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM fact_invalidations"
        ).fetchone() == (0,)
    assert event["outcome"] == "deny"
    assert event["chain_kind"] == "instance"
    assert event["action_code"] == "invalidate"
    assert event["reason_code"] == reason
    assert event["safe_request_fingerprint"] == fingerprint
    assert event["affected_fact_ids"] == []
    assert event["requested_scope"] is None
    assert event["grant_id"] is None
    assert event["command_digest"] is None
