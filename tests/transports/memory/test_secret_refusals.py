"""Every operation that screens text refuses a secret as ``remember`` does:
the failure names the policy, the rule and the field, never the text, the
audit reason names the rule, and the safe log names the refusal."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from memory_support import SCOPE, Api, Instance, serve

from cairn.authority.gate import SECRET_REJECTED_MESSAGE
from cairn.screening import POLICY_VERSION, SecretScreen

SECRET = "AKIATTD4UVLFC705B0VV"
TEXT = f"the key is {SECRET}"
RULE = f"{POLICY_VERSION}/provider-token"
REASON = "secret_provider_token"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _denials(instance: Instance) -> list[str]:
    rows = instance.rows("SELECT reason_code FROM audit_events WHERE outcome='deny'")
    return [reason for (reason,) in rows]


def _outcomes(err: str) -> list[tuple[str | None, str, str]]:
    records = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    return [
        (r.get("operation"), r["transport"], r["outcome_code"])
        for r in records
        if r["event"] == "request_completed"
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_every_secret_refusal_names_policy_rule_and_field(
    tmp_path: Path, transport: str, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor(segments=[])
    session, turn, attempt = str(uuid4()), str(uuid4()), str(uuid4())
    instanced = {
        "scope": SCOPE,
        "expected_instance_id": str(instance.config.instance_id),
    }
    in_session = {**instanced, "session_id": session}
    async with serve(instance) as http:
        api = Api(http, token, transport)

        async def commit(name: str, body: dict[str, Any]) -> dict[str, Any]:
            done = await api.call(name, body, key=str(uuid4()))
            assert done.get("outcome") == "committed", done
            result = done["result"]
            assert isinstance(result, dict)
            return result

        note = {"scope": SCOPE, "classification": "internal"}
        first = await commit(
            "remember",
            {**note, "facts": [{"body": "Batch is 32."}], "evidence_payload": "Log"},
        )
        second = await commit("remember", {**note, "facts": [{"body": "Batch is 64."}]})
        left, right = first["fact_ids"][0], second["fact_ids"][0]
        pair = {"scope": SCOPE, "left_fact_id": left, "right_fact_id": right}
        disagreement = await commit(
            "disagree", {**pair, "classification": "internal", "reason": "They differ."}
        )
        await commit("session-open", {**in_session, "classification": "internal"})
        await commit(
            "turn-begin", {**in_session, "turn_id": turn, "attempt_id": attempt}
        )
        prepare = {**in_session, "turn_id": turn, "attempt_id": attempt}
        proposal = {
            **instanced,
            "proposal_id": str(uuid4()),
            "source_fact_id": left,
            "target_scope": {"realm": "acme", "segments": []},
        }
        pending = {**proposal, "proposal_id": str(uuid4()), "reason": "Reusable"}
        await commit("propose", pending)

        cases: list[tuple[str, dict[str, Any], bool, str]] = [
            ("remember", {**note, "facts": [{"body": TEXT}]}, True, "facts[0].body"),
            ("recall", {"scope": SCOPE, "query": TEXT}, False, "query"),
            ("recall-page", {"scope": SCOPE, "query": TEXT}, False, "query"),
            (
                "evidence-window",
                {"scope": SCOPE, "evidence_id": first["evidence_id"], "query": TEXT},
                False,
                "query",
            ),
            ("suggest", {**instanced, "observation": TEXT}, False, "observation"),
            (
                "correct",
                {"fact_ids": [left], "reason": TEXT},
                True,
                "reason",
            ),
            (
                "disagree",
                {**pair, "classification": "internal", "reason": TEXT},
                True,
                "reason",
            ),
            (
                "resolve",
                {
                    "scope": SCOPE,
                    "disagreement_id": disagreement["relationship_id"],
                    "evidence_id": first["evidence_id"],
                    "selected_fact_id": left,
                    "reason": TEXT,
                },
                True,
                "reason",
            ),
            ("propose", {**proposal, "reason": TEXT}, True, "reason"),
            (
                "proposal-reject",
                {**instanced, "proposal_id": pending["proposal_id"], "reason": TEXT},
                True,
                "reason",
            ),
            (
                "turn-prepare",
                {**prepare, "response": TEXT, "observations": []},
                True,
                "response",
            ),
            (
                "turn-prepare",
                {
                    **prepare,
                    "response": "Done.",
                    "observations": [{"body": "Batch is 32."}, {"body": TEXT}],
                },
                True,
                "observations[1].body",
            ),
            (
                "turn-abandon",
                {**in_session, "turn_id": turn, "reason": TEXT},
                True,
                "reason",
            ),
        ]
        for name, body, keyed, field in cases:
            capsys.readouterr()
            before = _denials(instance)
            refused = await api.call(name, body, key=str(uuid4()) if keyed else None)
            err = capsys.readouterr().err
            correlation = refused["failure"].pop("correlation_id")
            assert refused == {
                "failure": {
                    "code": "secret_rejected",
                    "message": SECRET_REJECTED_MESSAGE,
                    "retry": "never",
                    "detail": {
                        "policy": POLICY_VERSION,
                        "rule": RULE,
                        "field_path": field,
                    },
                }
            }, name
            after = _denials(instance)
            for row in before:
                after.remove(row)
            assert after == [REASON], name
            operation = "memory_" + name.replace("-", "_")
            assert _outcomes(err) == [(operation, transport, "secret_rejected")]
            assert SECRET not in err and field not in err and RULE not in err, name
            assert correlation in err
        stored = instance.rows("SELECT canonical_event FROM audit_events")
        assert SECRET not in repr(stored)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_turn_refused_at_commit_names_the_observations_it_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A turn prepared under older rules, which let the text through."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    in_session = {
        "scope": SCOPE,
        "expected_instance_id": str(instance.config.instance_id),
        "session_id": str(uuid4()),
    }
    turn = {**in_session, "turn_id": str(uuid4())}
    attempt = {**turn, "attempt_id": str(uuid4())}
    observations = [{"body": "Batch is 32."}, {"body": TEXT}]
    prepare = {**attempt, "response": "Done.", "observations": observations}
    async with serve(instance) as http:
        api = Api(http, token, transport)
        opened = {**in_session, "classification": "internal"}
        await api.call("session-open", opened, key=str(uuid4()))
        await api.call("turn-begin", attempt, key=str(uuid4()))
        with monkeypatch.context() as older:
            older.setattr(SecretScreen, "screen", lambda *_: ())
            prepared = await api.call("turn-prepare", prepare, key=str(uuid4()))
        assert prepared.get("outcome") == "committed", prepared
        refused = await api.call("turn-commit", turn, key=str(uuid4()))
    assert refused["failure"]["code"] == "secret_rejected"
    assert refused["failure"]["detail"] == {
        "policy": POLICY_VERSION,
        "rule": RULE,
        "field_path": "observations[1].body",
    }
    assert instance.rows("SELECT count(*) FROM facts") == [(0,)]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_the_log_names_each_refusal_by_its_code(
    tmp_path: Path, transport: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """One request for each refusal that a caller can provoke here, the
    rejected credential included, which MCP answers before it knows a tool."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    elsewhere = {"realm": "acme", "segments": []}
    key = str(uuid4())
    note = {"scope": SCOPE, "classification": "internal"}
    async with serve(instance) as http:
        api = Api(http, token, transport)
        await api.remember("Batch is 32.", key=key)
        seen: list[tuple[str, str]] = []
        for name, body, given in (
            ("recall", {"scope": SCOPE, "query": "batch", "budget": 0}, None),
            ("recall", {"scope": elsewhere, "query": "batch"}, None),
            ("recall", {"scope": SCOPE, "query": SECRET}, None),
            ("remember", {**note, "facts": [{"body": "Batch is 64."}]}, key),
        ):
            capsys.readouterr()
            refused = await api.call(name, body, key=given)
            ((_, _, outcome),) = _outcomes(capsys.readouterr().err)
            seen.append((refused["failure"]["code"], outcome))
        # MCP refuses a credential before it knows the tool.
        path = "recall" if transport == "rest" else "mcp"
        denied = await http.post(
            f"/memory/v2/{path}", json={}, headers={"Authorization": "Bearer wrong"}
        )
        ((_, _, outcome),) = _outcomes(capsys.readouterr().err)
        seen.append((denied.json()["failure"]["code"], outcome))
        metrics = (await http.get("/metrics")).text
    codes = [
        "invalid_request",
        "authorisation_denied",
        "secret_rejected",
        "idempotency_conflict",
        "authentication_failed",
    ]
    assert seen == [(code, code) for code in codes]
    assert (
        'cairn_http_requests_total{operation="memory_recall",'
        f'outcome_code="secret_rejected",transport="{transport}"}} 1.0' in metrics
    )
