import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
import yaml
from support import catalogue_rows
from support.memory_catalogue import hand_over, store_for
from support.tamper import utf8

from cairn.catalogue import postgres_verifier
from cairn.catalogue.audit import ChainKind
from cairn.catalogue.verification import (
    TEXT_HASHES_NAMED,
    TextHashError,
    TextHashFault,
    VerificationError,
    VerificationReport,
)
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig, StoreConfig

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
_TS = "2026-08-05T12:00:00.000000Z"
_PRINCIPAL_ID = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
_ASSERTION_ID = UUID("30001000-0000-4000-8000-000000000000")
_FACT_ID = UUID("30001001-0000-4000-8000-000000000000")


def _config(data_path: Path, store: StoreConfig) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
        store=store,
    )


def _pg_config(data_path: Path) -> CairnConfig:
    """``_config`` with a ``store:`` block for a PostgreSQL catalogue of the
    test's at ``data_path``, initialised for ``INSTANCE_ID``."""
    return _config(data_path, store_for(data_path, INSTANCE_ID, NOW))


def _write_pg_config(path: Path, config: CairnConfig) -> None:
    """``config``, with its ``store:`` block, as a file ``cairn`` reads,
    after the test's own stores have handed the catalogue over."""
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), "utf-8")
    hand_over(config.paths.data)


@pytest.mark.postgres
def test_verify_outputs_only_safe_inventory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    data_path = tmp_path / "data"
    data_path.mkdir()
    config = _pg_config(data_path)
    config_path = tmp_path / "config.yaml"
    _write_pg_config(config_path, config)

    result = cli.main(["verify", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 0
    assert json.loads(captured.out) == {
        "assertion_count": 0,
        # PostgreSQL's Attic is a table of the catalogue, searched by it.
        "attic_search": {
            "mismatched": 0,
            "missing": 0,
            "outcome": "search_consistent",
            "searchable": 0,
            "unsearchable": 0,
        },
        "credential_count": 0,
        "event_count": 0,
        "evidence_count": 0,
        "evidence_outbox_depth": 0,
        "fact_count": 0,
        "grant_count": 0,
        "idempotency_count": 0,
        "instance_id": str(INSTANCE_ID),
        "invalidation_count": 0,
        "operation": "verify",
        "principal_count": 0,
        "projection_outbox_depth": 0,
        "realm_count": 0,
        "schema_version": postgres_verifier.current_schema_version(),
        "status": "ok",
        "supersession": {
            "fact_ids": [],
            "looped": 0,
            "outcome": "supersession_consistent",
            "self_superseded": 0,
        },
        "unbound_write_count": 0,
    }
    assert captured.out.count("\n") == 1
    assert captured.err == ""
    assert list(json.loads(captured.out)) == sorted(json.loads(captured.out))


@pytest.mark.postgres
def test_custody_corruption_returns_exit_four_without_content_leak(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    data_path = tmp_path / "data"
    data_path.mkdir()
    config = _pg_config(data_path)
    body = "fact-body-secret-sentinel"
    with catalogue_rows.write(data_path) as connection:
        _corrupt_custody(connection, body)
    config_path = tmp_path / "config.yaml"
    _write_pg_config(config_path, config)

    result = cli.main(["verify", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 4
    assert json.loads(captured.err) == {
        "code": "custody_value_invalid",
        "status": "error",
    }
    assert captured.out == ""
    assert body not in captured.err
    assert "facts" not in captured.err


def test_verify_names_the_audit_event_a_finding_is_about(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    event = SimpleNamespace(
        draft=SimpleNamespace(chain_kind=ChainKind.REALM, chain_identity="local"),
        sequence=7,
    )

    def refused(*args: object, **options: object) -> None:
        raise VerificationError("custody_binding_mismatch", event=cast(Any, event))

    monkeypatch.setattr(cli, "verify_catalogue", refused)

    result = cli._run_verify(cast(Any, None))

    captured = capsys.readouterr()
    assert result == 4
    assert json.loads(captured.err) == {
        "audit_event": {
            "chain_identity": "local",
            "chain_kind": "realm",
            "sequence": 7,
        },
        "code": "custody_binding_mismatch",
        "status": "error",
    }
    assert captured.out == ""


@pytest.mark.parametrize("accept", [False, True])
def test_verify_names_the_kept_hashes_at_fault_with_or_without_the_flag(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, accept: bool
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    many: list[tuple[str, str, TextHashFault]] = [
        (f"fact-{index:03}", "body", "missing") for index in range(TEXT_HASHES_NAMED)
    ]

    def refused(*args: object, **options: object) -> None:
        raise TextHashError(
            (
                *many,
                ("fact-last", "body", "wrong"),
                ("fact-last", "reason", "uncovered"),
            )
        )

    monkeypatch.setattr(cli, "verify_catalogue", refused)

    assert cli._run_verify(cast(Any, None), accept=accept) == 4

    captured = capsys.readouterr()
    assert json.loads(captured.err) == {
        "code": "custody_text_hash_invalid",
        "status": "error",
        "text_hashes": {
            "missing": TEXT_HASHES_NAMED,
            "wrong": 1,
            "uncovered": 1,
            "rows": [
                {"fact_id": fact, "text": text, "fault": fault}
                for fact, text, fault in many
            ],
        },
    }
    assert captured.out == ""


def _corrupt_custody(connection: catalogue_rows.Rows, body: str) -> None:
    """One realm, principal and assertion, and a fact of ``body`` whose
    scope is no scope path."""
    connection.execute(
        "INSERT INTO realms (realm_id, created_at) VALUES ('local', ?)", (_TS,)
    )
    connection.execute(
        "INSERT INTO audit_heads "
        "(chain_kind, chain_identity, last_sequence, last_hash) "
        "VALUES ('realm', 'local', 0, ?)",
        (bytes(32),),
    )
    connection.execute(
        "INSERT INTO principals (principal_id, kind, label, created_at) "
        "VALUES (?, 'workload', 'agent', ?)",
        (str(_PRINCIPAL_ID), _TS),
    )
    connection.execute(
        "INSERT INTO assertions (assertion_id, realm_id, scope_segments, "
        "classification, source_type, principal_id, observed_at, metadata, "
        "recorded_at) VALUES (?, 'local', '[]', 'internal', 'agent-claim', ?, "
        "NULL, NULL, ?)",
        (str(_ASSERTION_ID), str(_PRINCIPAL_ID), _TS),
    )
    # Canonical JSON, but no scope path — the gap the schema's array-shape
    # CHECK cannot close.
    connection.execute(
        "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
        "classification, assertion_id, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(_FACT_ID),
            "local",
            "[1,2,3]",
            utf8(body),
            "candidate",
            "internal",
            str(_ASSERTION_ID),
            _TS,
        ),
    )


def test_verify_payload_maps_every_count_to_its_own_key() -> None:
    """Thirteen distinct values, so no key can read another's count unseen.

    The safe-inventory test above runs against an empty catalogue where every
    count is 0, which cannot tell a correct mapping from a permuted one.
    """
    cli = importlib.import_module("cairn.runtime.cli")

    assert cli._verification_payload(
        VerificationReport(
            schema_version=6,
            instance_id=INSTANCE_ID,
            realm_count=1,
            event_count=2,
            idempotency_count=3,
            principal_count=4,
            credential_count=5,
            grant_count=6,
            assertion_count=7,
            fact_count=8,
            invalidation_count=9,
            evidence_count=10,
            evidence_outbox_depth=11,
            projection_outbox_depth=12,
            unbound_write_count=13,
        )
    ) == {
        "assertion_count": 7,
        "credential_count": 5,
        "event_count": 2,
        "evidence_count": 10,
        "evidence_outbox_depth": 11,
        "fact_count": 8,
        "grant_count": 6,
        "idempotency_count": 3,
        "instance_id": str(INSTANCE_ID),
        "invalidation_count": 9,
        "operation": "verify",
        "principal_count": 4,
        "projection_outbox_depth": 12,
        "realm_count": 1,
        "schema_version": 6,
        "status": "ok",
        "unbound_write_count": 13,
    }


def test_unexpected_catalogue_exception_is_bounded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    data_path = tmp_path / "data"
    data_path.mkdir()
    # A loopback store the injected verifier never connects to.
    config = _config(
        data_path,
        StoreConfig(
            host="127.0.0.1",
            port=5432,
            database="cairn",
            user="cairn_app",
            password_file=data_path / "absent-password",
            sslmode="disable",
        ),
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config.model_dump(mode="json")), "utf-8")
    sentinel = "raw-exception-secret-sentinel"

    def fail(_config: CairnConfig) -> None:
        raise RuntimeError(sentinel)

    monkeypatch.setattr(cli, "verify_catalogue", fail, raising=False)

    result = cli.main(["verify", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 3
    assert json.loads(captured.err) == {
        "code": "internal_error",
        "status": "error",
    }
    assert captured.out == ""
    assert sentinel not in captured.err
