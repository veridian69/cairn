import hashlib
import importlib
import itertools
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml
from support import catalogue_rows, catalogue_scan
from support.memory_catalogue import hand_over, store_for
from support.postgres import PostgresDatabase
from support.served import lease_free, store_block

import cairn.bootstrap.procedures as procedures_module
from cairn.authority.credentials import DATA_OPERATIONS, TOKEN_PATTERN, GrantOperation
from cairn.bootstrap.procedures import (
    BootstrapError,
    BootstrapResult,
    RecoveryResult,
    bootstrap_realm,
    recover_realm,
)
from cairn.catalogue.audit import AuditEvent, Scope, parse_canonical_audit_bytes
from cairn.catalogue.postgres_verifier import current_schema_version
from cairn.catalogue.store import CatalogueStore, StoreWriteConnection
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    CommitAmbiguity,
)
from cairn.catalogue.verification import (
    AtticSearchCheck,
    SupersessionCheck,
    VerificationReport,
    verify_catalogue,
)
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig, StoreConfig
from cairn.runtime.lease import LeaseError
from cairn.runtime.ownership import open_owner

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
_OTHER_INSTANCE_ID = UUID("22222222-2222-4222-8222-222222222222")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
_REALM = "acme"
_LABEL = "operator"


def _config(
    data_path: Path, store: StoreConfig, *, instance_id: UUID = INSTANCE_ID
) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=instance_id,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
        store=store,
    )


def _write_config(path: Path, config: CairnConfig) -> None:
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), "utf-8")
    hand_over(config.paths.data)


def _pg_migrated(tmp_path: Path) -> CairnConfig:
    """A configuration for the test's provisioned PostgreSQL catalogue."""
    data_path = tmp_path / "data"
    data_path.mkdir()
    return _config(data_path, store_for(data_path, INSTANCE_ID, NOW))


def _owning[T](config: CairnConfig, call: Callable[[], T]) -> T:
    """``call()``, an offline command that owns the catalogue by ``config``
    for its length: on PostgreSQL the catalogue is handed over before it
    and after it (``support.memory_catalogue.hand_over``)."""
    hand_over(config.paths.data)
    try:
        return call()
    finally:
        hand_over(config.paths.data)


def _uuid_seq(start: int) -> Callable[[], UUID]:
    counter = itertools.count(start)

    def factory() -> UUID:
        return UUID(f"{next(counter):08x}-0000-4000-8000-000000000000")

    return factory


def _fixed_entropy(value: int = 7) -> Callable[[int], bytes]:
    return lambda size: bytes([value]) * size


def _bootstrap(config: CairnConfig, *, realm_id: str = _REALM) -> BootstrapResult:
    return _owning(
        config,
        lambda: bootstrap_realm(
            config,
            realm_id=realm_id,
            label=_LABEL,
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x10000000),
            entropy=_fixed_entropy(),
        ),
    )


def _recover(config: CairnConfig, **arguments: Any) -> RecoveryResult:
    return _owning(config, lambda: recover_realm(config, **arguments))


def _lose_after_commit(connection: StoreWriteConnection) -> None:
    connection.commit()
    raise CommitAmbiguity


def _ambiguous_transactions(
    data_path: CatalogueStore,
    clock: Callable[[], datetime],
    uuid_factory: Callable[[], UUID],
) -> CatalogueTransactions:
    return CatalogueTransactions(
        data_path,
        writer_gate=threading.Lock(),
        clock=clock,
        uuid_factory=uuid_factory,
        commit=_lose_after_commit,
    )


def _count(data_path: Path, table: str) -> int:
    ((count,),) = catalogue_rows.rows(data_path, f"SELECT count(*) FROM {table}")
    return int(count)


def _audit_event(data_path: Path, chain_identity: str, sequence: int) -> AuditEvent:
    found = catalogue_rows.rows(
        data_path,
        "SELECT canonical_event FROM audit_events WHERE chain_kind = 'realm' "
        "AND chain_identity = ? AND sequence = ?",
        (chain_identity, sequence),
    )
    assert len(found) == 1
    return parse_canonical_audit_bytes(found[0][0])


def _snapshot(data_path: Path) -> dict[str, list[str]]:
    """Every row of every table, in an order of its own."""
    return {
        table: sorted(
            repr(row)
            for row in catalogue_rows.rows(data_path, f"SELECT * FROM {table}")
        )
        for table in catalogue_rows.tables(data_path)
    }


def _grant_rows(data_path: Path, realm_id: str) -> list[Any]:
    return catalogue_rows.rows(
        data_path,
        "SELECT grant_id, principal_id, operations, delegable_operations, "
        "issued_by, expires_at FROM grants WHERE realm_id = ? ORDER BY grant_id",
        (realm_id,),
    )


# === Step 1: bootstrap_realm =================================================


@pytest.mark.postgres
def test_bootstrap_creates_everything_in_one_transaction(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)

    result = _bootstrap(config)

    assert _count(config.paths.data, "realms") == 1
    assert _count(config.paths.data, "principals") == 1
    assert _count(config.paths.data, "credentials") == 1
    assert _count(config.paths.data, "grants") == 3

    genesis = _audit_event(config.paths.data, _REALM, 1)
    assert genesis.sequence == 1
    assert genesis.draft.action_kind.value == "system"
    assert genesis.draft.action_code == "realm-genesis"
    assert genesis.draft.outcome.value == "allow"
    assert genesis.draft.reason_code == "realm_created"
    assert genesis.draft.principal_id is None

    admin = _audit_event(config.paths.data, _REALM, 2)
    assert admin.sequence == 2
    assert admin.draft.action_kind.value == "administration"
    assert admin.draft.action_code == "realm-bootstrap"
    assert admin.draft.outcome.value == "allow"
    assert admin.draft.reason_code == "bootstrap_completed"
    assert admin.draft.principal_id is None
    assert admin.draft.requested_scope == Scope(_REALM, ())
    assert admin.draft.affected_grant_ids == tuple(sorted(result.grant_ids, key=str))

    grants = _grant_rows(config.paths.data, _REALM)
    assert len(grants) == 3
    operations_by_grant = {row[0]: json.loads(row[2]) for row in grants}
    assert sorted(operations_by_grant.values()) == [
        ["audit-read"],
        ["grant-manage"],
        sorted(op.value for op in DATA_OPERATIONS),
    ]
    for (
        _grant_id,
        principal_id,
        _operations,
        _delegable,
        issued_by,
        expires_at,
    ) in grants:
        assert principal_id == str(result.principal_id)
        assert issued_by is None
        assert expires_at is None
    manage_grant = next(row for row in grants if json.loads(row[2]) == ["grant-manage"])
    assert json.loads(manage_grant[3]) == [
        "audit-read",
        "ingest",
        "invalidate",
        "promote",
        "retrieve",
    ]


@pytest.mark.postgres
def test_postgres_bootstrap_realm_output_verifies_cleanly(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)
    before = _owning(config, lambda: verify_catalogue(config))

    _bootstrap(config)

    assert _owning(config, lambda: verify_catalogue(config)) == VerificationReport(
        schema_version=current_schema_version(),
        instance_id=INSTANCE_ID,
        realm_count=1,
        event_count=before.event_count + 2,
        idempotency_count=0,
        principal_count=1,
        credential_count=1,
        grant_count=3,
        assertion_count=0,
        fact_count=0,
        invalidation_count=0,
        evidence_count=0,
        evidence_outbox_depth=0,
        projection_outbox_depth=0,
        attic_search=AtticSearchCheck(
            complete=True, searchable=0, unsearchable=0, missing=0, mismatched=0
        ),
        supersession=SupersessionCheck("supersession_consistent", 0, 0, ()),
    )


@pytest.mark.postgres
def test_postgres_failure_after_genesis_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _pg_migrated(tmp_path)
    before = _snapshot(config.paths.data)

    def raise_after_genesis(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected failure after genesis")

    monkeypatch.setattr(procedures_module, "_insert_root_grant", raise_after_genesis)

    with pytest.raises(RuntimeError, match="^injected failure after genesis$"):
        _bootstrap(config)

    after = _snapshot(config.paths.data)
    # The bootstrap command legitimately publishes ownership before it writes.
    before.pop("instance_gate")
    after.pop("instance_gate")
    assert after == before


@pytest.mark.postgres
def test_postgres_bootstrap_refuses_absent_catalogue(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    config = _config(tmp_path, store_block(postgres_empty_database, tmp_path))

    with pytest.raises(LeaseError) as caught:
        bootstrap_realm(
            config,
            realm_id=_REALM,
            label=_LABEL,
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x10000000),
            entropy=_fixed_entropy(),
        )

    assert (caught.value.code, caught.value.detail) == (
        "data_unavailable",
        "catalogue_not_migrated",
    )
    lease_free(postgres_empty_database)


@pytest.mark.postgres
def test_postgres_bootstrap_refuses_instance_mismatch(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)
    before = _snapshot(config.paths.data)
    mismatched = config.model_copy(update={"instance_id": _OTHER_INSTANCE_ID})

    with pytest.raises(BootstrapError) as caught:
        _bootstrap(mismatched)

    assert caught.value.code == "instance_mismatch"
    assert _count(config.paths.data, "realms") == 0
    assert _snapshot(config.paths.data) == before


@pytest.mark.postgres
def test_bootstrap_token_secret_never_reaches_the_postgres_store(
    tmp_path: Path,
) -> None:
    """The token's secret component is in nothing the store sent during bootstrap
    procedure, statement text or bound value, and in no committed value of
    any table; only its SHA-256 verifier is stored. A logical scan sees
    committed rows only, so the recording carries the claim for everything
    the server could have written (``support.catalogue_scan``'s stated
    limits)."""
    config = _pg_migrated(tmp_path)

    with catalogue_scan.recording(config.paths.data) as sent:
        result = _bootstrap(config)

    assert TOKEN_PATTERN.fullmatch(result.token) is not None
    secret_component = result.token.rsplit(".", 1)[1].encode()
    verifier = hashlib.sha256(secret_component).digest()

    assert sent.find(secret_component) == []
    assert sent.find(verifier) != []
    assert catalogue_scan.scan(config.paths.data).find(secret_component) == []
    ((stored_verifier,),) = catalogue_rows.rows(
        config.paths.data,
        "SELECT verifier FROM credentials WHERE credential_id = ?",
        (str(result.credential_id),),
    )
    assert bytes(stored_verifier) == verifier


# === Step 2: recover_realm ====================================================


@pytest.mark.postgres
def test_recover_with_principal_creates_replacement_grant_manage_grant(
    tmp_path: Path,
) -> None:
    config = _pg_migrated(tmp_path)
    bootstrapped = _bootstrap(config)

    result = _recover(
        config,
        realm_id=_REALM,
        principal_id=bootstrapped.principal_id,
        label=None,
        clock=lambda: NOW,
        uuid_factory=_uuid_seq(0x30000000),
        entropy=_fixed_entropy(9),
    )

    assert isinstance(result, RecoveryResult)
    assert result.principal_id == bootstrapped.principal_id
    assert result.credential_id is None
    assert result.token is None
    assert _count(config.paths.data, "principals") == 1
    assert _count(config.paths.data, "credentials") == 1

    grants = _grant_rows(config.paths.data, _REALM)
    new_grant = next(row for row in grants if row[0] == str(result.grant_id))
    assert json.loads(new_grant[2]) == ["grant-manage"]
    assert new_grant[4] is None  # issued_by
    assert json.loads(new_grant[3]) == [
        "audit-read",
        "ingest",
        "invalidate",
        "promote",
        "retrieve",
    ]

    event = _audit_event(config.paths.data, _REALM, 3)
    assert event.draft.action_kind.value == "administration"
    assert event.draft.action_code == "realm-recover"
    assert event.draft.reason_code == "recovery_grant_issued"
    assert event.draft.principal_id is None
    assert event.draft.affected_grant_ids == (result.grant_id,)


@pytest.mark.postgres
def test_recover_with_label_creates_new_principal_and_credential(
    tmp_path: Path,
) -> None:
    config = _pg_migrated(tmp_path)
    bootstrapped = _bootstrap(config)

    result = _recover(
        config,
        realm_id=_REALM,
        principal_id=None,
        label="rescuer",
        clock=lambda: NOW,
        uuid_factory=_uuid_seq(0x30000000),
        entropy=_fixed_entropy(9),
    )

    assert result.principal_id != bootstrapped.principal_id
    assert result.credential_id is not None
    assert result.token is not None
    assert TOKEN_PATTERN.fullmatch(result.token) is not None
    assert _count(config.paths.data, "principals") == 2
    assert _count(config.paths.data, "credentials") == 2


@pytest.mark.parametrize("realm_id", ["acme\x00", "Acme", "", "a" * 64])
def test_bootstrap_and_recover_refuse_an_invalid_realm_id_before_the_store(
    tmp_path: Path, realm_id: str
) -> None:
    # Reaching the store would fail on the missing password file.
    data_path = tmp_path / "absent"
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

    with pytest.raises(BootstrapError) as bootstrapped:
        bootstrap_realm(
            config,
            realm_id=realm_id,
            label="operator",
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x30000000),
            entropy=_fixed_entropy(),
        )
    with pytest.raises(BootstrapError) as recovered:
        recover_realm(
            config,
            realm_id=realm_id,
            principal_id=None,
            label="operator",
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x30000000),
            entropy=_fixed_entropy(),
        )

    assert (bootstrapped.value.code, recovered.value.code) == (
        "invalid_realm",
        "invalid_realm",
    )


@pytest.mark.postgres
def test_recover_refuses_unknown_realm(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)

    with pytest.raises(BootstrapError) as caught:
        _recover(
            config,
            realm_id=_REALM,
            principal_id=UUID("22222222-0000-4000-8000-000000000000"),
            label=None,
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x30000000),
            entropy=_fixed_entropy(),
        )

    assert caught.value.code == "realm_unknown"


@pytest.mark.postgres
def test_recover_refuses_unknown_principal(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)
    _bootstrap(config)

    with pytest.raises(BootstrapError) as caught:
        _recover(
            config,
            realm_id=_REALM,
            principal_id=UUID("99999999-0000-4000-8000-000000000000"),
            label=None,
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x30000000),
            entropy=_fixed_entropy(),
        )

    assert caught.value.code == "principal_unknown"


@pytest.mark.postgres
def test_recover_refuses_both_selectors(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)
    bootstrapped = _bootstrap(config)

    with pytest.raises(BootstrapError) as caught:
        _recover(
            config,
            realm_id=_REALM,
            principal_id=bootstrapped.principal_id,
            label="rescuer",
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x30000000),
            entropy=_fixed_entropy(),
        )

    assert caught.value.code == "invalid_selector"


@pytest.mark.postgres
def test_recover_refuses_neither_selector(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)
    _bootstrap(config)

    with pytest.raises(BootstrapError) as caught:
        _recover(
            config,
            realm_id=_REALM,
            principal_id=None,
            label=None,
            clock=lambda: NOW,
            uuid_factory=_uuid_seq(0x30000000),
            entropy=_fixed_entropy(),
        )

    assert caught.value.code == "invalid_selector"


@pytest.mark.postgres
def test_recover_rerun_creates_further_replacement_grant(tmp_path: Path) -> None:
    config = _pg_migrated(tmp_path)
    bootstrapped = _bootstrap(config)

    first = _recover(
        config,
        realm_id=_REALM,
        principal_id=bootstrapped.principal_id,
        label=None,
        clock=lambda: NOW,
        uuid_factory=_uuid_seq(0x30000000),
        entropy=_fixed_entropy(9),
    )
    second = _recover(
        config,
        realm_id=_REALM,
        principal_id=bootstrapped.principal_id,
        label=None,
        clock=lambda: NOW,
        uuid_factory=_uuid_seq(0x40000000),
        entropy=_fixed_entropy(9),
    )

    assert first.grant_id != second.grant_id
    revoked = catalogue_rows.rows(
        config.paths.data, "SELECT grant_id FROM grant_revocations"
    )
    assert revoked == []
    grants = _grant_rows(config.paths.data, _REALM)
    grant_ids = {row[0] for row in grants}
    assert {str(first.grant_id), str(second.grant_id)} <= grant_ids


@pytest.mark.postgres
def test_recover_new_grant_delegable_operations_never_contains_grant_manage(
    tmp_path: Path,
) -> None:
    config = _pg_migrated(tmp_path)
    bootstrapped = _bootstrap(config)

    result = _recover(
        config,
        realm_id=_REALM,
        principal_id=bootstrapped.principal_id,
        label=None,
        clock=lambda: NOW,
        uuid_factory=_uuid_seq(0x30000000),
        entropy=_fixed_entropy(9),
    )

    grants = _grant_rows(config.paths.data, _REALM)
    new_grant = next(row for row in grants if row[0] == str(result.grant_id))
    assert GrantOperation.GRANT_MANAGE.value not in json.loads(new_grant[3])


# === Step 3: CLI ==============================================================


@pytest.mark.postgres
def test_bootstrap_cli_outputs_one_sorted_json_object_with_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    result = cli.main(
        [
            "bootstrap",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--label",
            _LABEL,
        ]
    )

    captured = capsys.readouterr()
    assert result == 0
    payload = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert payload["operation"] == "bootstrap"
    assert payload["instance_id"] == str(INSTANCE_ID)
    assert payload["realm_id"] == _REALM
    assert UUID(payload["principal_id"]).version == 4
    assert UUID(payload["credential_id"]).version == 4
    assert len(payload["grant_ids"]) == 3
    assert TOKEN_PATTERN.fullmatch(payload["token"]) is not None
    assert captured.out.count("\n") == 1
    assert captured.err == ""


@pytest.mark.postgres
def test_recover_cli_with_principal_omits_credential_and_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    bootstrapped = _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    result = cli.main(
        [
            "recover",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--principal",
            str(bootstrapped.principal_id),
        ]
    )

    captured = capsys.readouterr()
    assert result == 0
    payload = json.loads(captured.out)
    assert payload["operation"] == "recover"
    assert payload["principal_id"] == str(bootstrapped.principal_id)
    assert payload["credential_id"] is None
    assert payload["token"] is None
    assert captured.err == ""


@pytest.mark.postgres
def test_recover_cli_with_label_returns_token_once(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    result = cli.main(
        [
            "recover",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--label",
            "rescuer",
        ]
    )

    captured = capsys.readouterr()
    assert result == 0
    payload = json.loads(captured.out)
    assert payload["credential_id"] is not None
    assert TOKEN_PATTERN.fullmatch(payload["token"]) is not None


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("command", "selectors"),
    [
        ("bootstrap", []),
        ("recover", []),
        ("recover", ["--principal", str(INSTANCE_ID), "--label", "rescuer"]),
    ],
    ids=["bootstrap-missing-label", "recover-neither", "recover-both"],
)
def test_postgres_cli_invalid_selectors_exit_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    selectors: list[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    if command == "recover":
        _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    before = _snapshot(config.paths.data)

    with pytest.raises(SystemExit) as raised:
        cli.main([command, "--config", str(config_path), "--realm", _REALM, *selectors])

    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert captured.out == ""
    assert json.loads(captured.err) == {"code": "invalid_arguments", "status": "error"}
    assert _snapshot(config.paths.data) == before


@pytest.mark.postgres
def test_bootstrap_cli_existing_realm_exits_four(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    before = _owning(config, lambda: verify_catalogue(config))

    result = cli.main(
        [
            "bootstrap",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--label",
            _LABEL,
        ]
    )

    captured = capsys.readouterr()
    assert result == 4
    assert json.loads(captured.err) == {
        "code": "realm_exists",
        "status": "error",
    }
    assert captured.out == ""
    assert _owning(config, lambda: verify_catalogue(config)) == before


@pytest.mark.postgres
def test_recover_cli_unknown_realm_exits_four(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    result = cli.main(
        [
            "recover",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--label",
            "rescuer",
        ]
    )

    captured = capsys.readouterr()
    assert result == 4
    assert json.loads(captured.err) == {
        "code": "realm_unknown",
        "status": "error",
    }
    assert captured.out == ""


@pytest.mark.postgres
def test_bootstrap_cli_ambiguous_commit_exits_three(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    monkeypatch.setattr(procedures_module, "_transactions", _ambiguous_transactions)

    result = cli.main(
        [
            "bootstrap",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--label",
            _LABEL,
        ]
    )

    captured = capsys.readouterr()
    assert result == 3
    assert json.loads(captured.err) == {
        "code": "commit_outcome_unknown",
        "status": "error",
    }
    assert captured.out == ""
    assert _count(config.paths.data, "realms") == 1


@pytest.mark.postgres
def test_bootstrap_cli_unexpected_exception_is_bounded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    sentinel = "raw-exception-secret-sentinel"

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(sentinel)

    monkeypatch.setattr(cli, "bootstrap_realm", fail, raising=False)

    result = cli.main(
        [
            "bootstrap",
            "--config",
            str(config_path),
            "--realm",
            _REALM,
            "--label",
            _LABEL,
        ]
    )

    captured = capsys.readouterr()
    assert result == 3
    assert json.loads(captured.err) == {
        "code": "internal_error",
        "status": "error",
    }
    assert captured.out == ""
    assert sentinel not in captured.err


@pytest.mark.postgres
@pytest.mark.parametrize("command", ["bootstrap", "recover"])
@pytest.mark.parametrize(
    "label",
    ["Local administrator", "", "1admin", "-admin", "admin-", "a" * 64, "admin\n"],
)
def test_cli_invalid_label_is_explicit_and_leaves_catalogue_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    label: str,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    if command == "recover":
        _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    before = _snapshot(config.paths.data)

    result = cli.main(
        [command, "--config", str(config_path), "--realm", _REALM, f"--label={label}"]
    )

    captured = capsys.readouterr()
    assert result == 4
    assert captured.out == ""
    assert json.loads(captured.err) == {"status": "error", "code": "invalid_label"}
    assert _snapshot(config.paths.data) == before


@pytest.mark.postgres
@pytest.mark.parametrize("command", ["bootstrap", "recover"])
@pytest.mark.parametrize("label", ["a", "local-administrator", "a" * 63])
def test_cli_accepts_valid_label_boundaries(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    label: str,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    if command == "recover":
        _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    result = cli.main(
        [command, "--config", str(config_path), "--realm", _REALM, "--label", label]
    )

    captured = capsys.readouterr()
    assert result == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert TOKEN_PATTERN.fullmatch(payload["token"]) is not None
    assert catalogue_rows.rows(
        config.paths.data,
        "SELECT label FROM principals WHERE principal_id = ?",
        (payload["principal_id"],),
    ) == [(label,)]


@pytest.mark.postgres
@pytest.mark.parametrize("command", ["bootstrap", "recover"])
def test_cli_invalid_label_is_rejected_before_the_postgres_lease(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """The label is checked before the catalogue's lease is asked for: with
    another owner holding it, an invalid label is still ``invalid_label``,
    not ``already_locked``."""
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    owner = open_owner(config)
    owner.acquire()
    try:
        result = cli.main(
            [
                command,
                "--config",
                str(config_path),
                "--realm",
                _REALM,
                "--label",
                "Local administrator",
            ]
        )
    finally:
        owner.release()
    captured = capsys.readouterr()
    assert result == 4
    assert captured.out == ""
    assert json.loads(captured.err) == {"status": "error", "code": "invalid_label"}


@pytest.mark.postgres
@pytest.mark.parametrize("command", ["bootstrap", "recover"])
def test_a_taken_label_is_its_own_refusal_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = _pg_migrated(tmp_path)
    _bootstrap(config)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)
    before = _owning(config, lambda: verify_catalogue(config))
    realm = "second" if command == "bootstrap" else _REALM

    result = cli.main(
        [
            command, "--config", str(config_path),
            "--realm", realm, "--label", _LABEL,
        ]
    )  # fmt: skip

    captured = capsys.readouterr()
    assert json.loads(captured.err) == {"code": "label_exists", "status": "error"}
    assert result == 4
    assert captured.out == ""
    assert _count(config.paths.data, "principals") == 1
    assert _count(config.paths.data, "realms") == 1
    assert _owning(config, lambda: verify_catalogue(config)) == before
