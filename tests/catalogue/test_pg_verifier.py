"""The verifier on a PostgreSQL store (plan slice 3, PR D, Task D1).

Each tampering is performed as the bootstrap superuser or as
``cairn_owner`` on the test's own clone, and each test asserts the exact
code a whole run gives, in the order ``postgres_verifier`` documents: the
packaged manifest and the definition digest, both before any store
transaction is opened, then the store marker, the newest migration
version, the history, the engine checks, the logical checks and the
closing check. The tamper helpers are
local to this file; the reusable tamper fixture is PR E's.

The custody of the Attic (slice 5, PR 5.2, design note 2) is tested at
the end, on the ``catalogue`` fixture's PostgreSQL case and through
``catalogue.tamper``: every state of the plan's "Custody states", the
precedence, the paged reads' bounds, and the timeout mapping at a named
custody statement, through the CLI and a server's start too.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import re
import secrets
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from importlib.resources import files
from io import StringIO
from itertools import count
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import psycopg
import pytest
from asgi_lifespan import LifespanManager
from psycopg import sql
from starlette.datastructures import Headers
from support import catalogue_scan, pg_catalogue, served
from support.catalogue_fixture import Catalogue
from support.postgres import PostgresDatabase, PostgresLogin
from support.stored_texts import (
    DAMAGE,
    STORED_TEXTS,
    require_bound,
    write_every_text,
    write_other_reasons,
)
from support.tamper import connect as pg_connect
from test_verification import (
    _CUSTODY_AGENT_ID,
    _CUSTODY_CREDENTIAL_ID,
    _CUSTODY_SCOPE,
    _EVIDENCE_PAYLOAD,
    _EXACT_EVIDENCE_ID,
    _EXTERNAL_EVIDENCE_ID,
    _INTACT_EVIDENCE,
    _INTACT_EVIDENCE_OUTBOX,
    _INTACT_EXACT_EVIDENCE,
    _LATER,
    _PROMOTED_FACT_ID,
    _SECOND_TAMPER_ID,
    _SEGMENTS,
    _SOURCE_FACT_ID,
    _TAMPER_ID,
    INSTANCE_ID,
    NOW,
    Step,
    _append,
    _copier,
    _custody_authority,
    _draft,
    _note,
    _row,
    _seed_custody_catalogue,
    _tamper,
    bind_nothing,
    insert_grant,
)

from cairn.administration.commands import (
    CairnAdministration,
    CreateGrant,
    CreatePrincipal,
    IssueCredential,
    RevokeCredential,
    RevokeGrant,
)
from cairn.authority import session_types
from cairn.authority.credentials import (
    CredentialAuthenticator,
    GrantOperation,
    PrincipalKind,
    mint_token,
)
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.grants import ProposedGrant
from cairn.authority.memory import CairnMemory, Disagree, Resolve
from cairn.authority.mutations import (
    CairnAuthority,
    Descriptors,
    IngestAssertion,
    InvalidateFacts,
    Supersede,
)
from cairn.authority.sessions import CairnSessions
from cairn.catalogue import (
    custody_binding,
    paged_reads,
    pg_definition,
    postgres_store,
    postgres_verifier,
    proposal_verification,
    session_verification,
    verification,
)
from cairn.catalogue.audit import (
    ZERO_HASH,
    ActionKind,
    AuditDraft,
    ChainKind,
    Classification,
    Outcome,
    Scope,
    ScopeSegment,
    TrustClass,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.descriptors import MAX_DESCRIPTOR_BYTES
from cairn.catalogue.pg_migration import PgMigrationError, initialise_instance
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.sql_scan import normalise, to_numbered
from cairn.catalogue.store import (
    UTF8_HEX,
    StoreContention,
    StoreError,
    StoreIdentity,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    Rejected,
    Replayed,
)
from cairn.catalogue.verification import (
    VerificationError,
    _rebuild_scope_index,
    rebuild_scope_index_store,
    verify_store,
)
from cairn.evidence import pg_attic
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations import derive_descriptors
from cairn.runtime import cli, composition
from cairn.runtime.config import CairnConfig
from cairn.runtime.logging import configure_logging
from cairn.screening import SecretScreen
from cairn.transports.v1.auth import authenticate_request

pytestmark = pytest.mark.postgres

_REALM_INSERT = "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)"
_REALM_HEAD = (
    "INSERT INTO audit_heads "
    "(chain_kind, chain_identity, last_sequence, last_hash) "
    "VALUES ('realm', ?, 0, ?)"
)


@pytest.fixture
def database(postgres_database: PostgresDatabase) -> PostgresDatabase:
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)
    return postgres_database


@pytest.fixture
def store(
    database: PostgresDatabase,
    postgres_leases: pg_catalogue.Leases,
    _statement_log_parent: Path | None,
) -> Iterator[PostgresStore]:
    """Logged like the fixture's stores, so the execution inventory counts
    what the verifier and the rebuild send here."""
    opened = PostgresStore(
        database.app.login(),
        lease=postgres_leases.lease(database.app.login()),
        statement_log=_statement_log_parent,
    )
    try:
        yield opened
    finally:
        opened.close()


def _run(login: PostgresLogin, *statements: str | sql.Composable) -> None:
    """``statements`` in one transaction as ``login``, committed."""
    with pg_connect(login.conninfo()) as connection:
        for statement in statements:
            connection.execute(statement)  # type: ignore[arg-type]


def _replica(database: PostgresDatabase, *statements: str) -> None:
    """As the superuser, with every trigger, foreign-key ones included,
    held off for one transaction; definitions stay as they are."""
    _run(database, "SET LOCAL session_replication_role = replica", *statements)


def _scalar(login: PostgresLogin, query: str) -> Any:
    with pg_connect(login.conninfo()) as connection:
        row = connection.execute(query).fetchone()
    assert row is not None
    return row[0]


def _code(store: PostgresStore) -> str:
    with pytest.raises(VerificationError) as caught:
        verify_store(store, INSTANCE_ID)
    return caught.value.code


def _engine_code(store: PostgresStore) -> str:
    """What the engine checks themselves report, run directly: a whole run
    does not reach them on a catalogue whose definition differs."""
    with postgres_verifier._engine_transaction(store) as raw:
        return postgres_verifier._engine_code(
            raw, postgres_verifier._packaged().triggers
        )


@pytest.fixture
def engine_texts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every text the engine connections send, in order."""
    texts: list[str] = []
    engines: set[int] = set()
    connect = postgres_verifier._connect
    execute = psycopg.Connection.execute

    def connecting(target: PostgresStore) -> psycopg.Connection[Any]:
        raw = connect(target)
        engines.add(id(raw))
        return raw

    def recording(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        if id(self) in engines:
            texts.append(query if isinstance(query, str) else query.as_string(self))
        return execute(self, query, *args, **kwargs)

    monkeypatch.setattr(postgres_verifier, "_connect", connecting)
    monkeypatch.setattr(psycopg.Connection, "execute", recording)
    return texts


@pytest.fixture
def store_texts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every text any store sends, through the seam into libpq."""
    texts: list[str] = []
    real = postgres_store._send

    def recording(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        texts.append(text.decode())
        return real(pgconn, text, *rest)

    monkeypatch.setattr(postgres_store, "_send", recording)
    return texts


def _beyond_ownership(texts: list[str]) -> list[str]:
    """What a store sent besides the sample that ends every verification,
    ``owned_now()``, and the reset of the connection it borrowed for it.
    The sample itself names nothing of Cairn's and can resolve nothing of
    Cairn's: it reads the server's own views, in a read-only transaction
    with no Cairn schema on its search path."""
    samples = [text for text in texts if "pg_stat_clear_snapshot" in text]
    for sample in samples:
        assert sample.startswith(
            "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
            "SET LOCAL search_path = pg_catalog, pg_temp; "
            "SET LOCAL jit = off; "
        )
        assert sample.endswith("; ROLLBACK")
        assert "cairn" not in sample and "instance_gate" not in sample
        # No comparison is left to operator resolution.
        assert " = " not in sample.split("; ", 3)[3]
    return [text for text in texts if text not in samples and text != "RESET ALL"]


def _seed(store: PostgresStore) -> None:
    """A realm, its head and one realm event with scope-index rows, all
    through the store as cairn_app."""
    with store.write() as connection:
        connection.execute(_REALM_INSERT, ("local", canonical_timestamp(NOW)))
        connection.execute(_REALM_HEAD, ("local", ZERO_HASH))
        connection.commit()
    ids = iter(
        __import__("uuid").UUID(f"3333333{n}-3333-4333-8333-333333333333")
        for n in range(10)
    )
    transactions = CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: next(ids),
    )
    transactions.append_audit(_draft("first_check"))
    transactions.append_audit(
        replace(
            _draft("realm_check"),
            chain_kind=ChainKind.REALM,
            chain_identity="local",
            source_scope=Scope(realm="local", segments=()),
            requested_scope=Scope(
                realm="local",
                segments=(ScopeSegment(kind="job", identifier="job/1"),),
            ),
        )
    )


def test_a_clean_initialised_clone_verifies(store: PostgresStore) -> None:
    report = verify_store(store, INSTANCE_ID)
    assert (report.instance_id, report.event_count, report.realm_count) == (
        INSTANCE_ID,
        0,
        0,
    )
    # The packaged head's version, as describe() gives it.
    assert report.schema_version == store.describe().schema_version == 4


def test_a_populated_clone_verifies_and_rebuilds(store: PostgresStore) -> None:
    _seed(store)
    report = verify_store(store, INSTANCE_ID)
    assert (report.event_count, report.realm_count) == (2, 1)
    with store.write() as connection:
        connection.execute("DELETE FROM audit_scope_index")
        connection.commit()
    with pytest.raises(VerificationError) as caught:
        verify_store(store, INSTANCE_ID)
    assert caught.value.code == "scope_index_invalid"
    assert rebuild_scope_index_store(store, INSTANCE_ID).event_count == 2
    assert verify_store(store, INSTANCE_ID).event_count == 2


def test_another_instance_is_instance_mismatch(store: PostgresStore) -> None:
    other = __import__("uuid").UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    with pytest.raises(VerificationError) as caught:
        verify_store(store, other)
    assert caught.value.code == "instance_mismatch"


def test_describe_reports_the_postgres_identity(store: PostgresStore) -> None:
    identity = store.describe()
    assert identity == StoreIdentity(
        backend="postgres",
        schema_version=4,
        store_marker=postgres_verifier.STORE_MARKER,
        instance_id=str(INSTANCE_ID),
    )
    with pytest.raises(AttributeError):
        identity.schema_version = 99  # type: ignore[misc]


def test_describe_reports_a_missing_marker_without_judging_it(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _replica(database, "DELETE FROM cairn.store_marker")
    assert store.describe().store_marker is None


# --- Identity and history ------------------------------------------------------


def test_a_missing_store_marker_is_application_id_mismatch(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _replica(database, "DELETE FROM cairn.store_marker")
    assert _code(store) == "application_id_mismatch"


def test_a_newer_migration_version_is_schema_version_mismatch(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _replica(
        database, "UPDATE cairn.schema_migrations SET version = 5 WHERE version = 4"
    )
    assert _code(store) == "schema_version_mismatch"


def test_a_wrong_history_row_is_migration_history_invalid(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _replica(
        database,
        "UPDATE cairn.schema_migrations SET sql_sha256 = '\\x" + "00" * 32 + "'::bytea",
    )
    assert _code(store) == "migration_history_invalid"


def test_a_failure_reading_live_history_is_migration_history_invalid(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_: object) -> None:
        raise StoreError("the live schema identity could not be read")

    monkeypatch.setattr(postgres_verifier, "read_schema_identity", refuse)
    assert _code(store) == "migration_history_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "migration_history_invalid"


def test_a_rebuild_whose_commit_is_lost_is_catalogue_unavailable(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = postgres_store._send

    def lose(pgconn: Any, text: bytes, *rest: Any) -> Any:
        if text == b"COMMIT":
            raise OSError("the server closed the connection")
        return real(pgconn, text, *rest)

    monkeypatch.setattr(postgres_store, "_send", lose)
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"


# --- A definition that differs from the pin ------------------------------------


def _trigger_definition(database: PostgresDatabase, name: str) -> str:
    return str(
        _scalar(
            database,
            "SELECT pg_catalog.pg_get_triggerdef(oid) FROM pg_catalog.pg_trigger "
            f"WHERE tgname = '{name}'",
        )
    )


_DEFINITION_TAMPERS: dict[str, Callable[[PostgresDatabase], None]] = {
    "dropped-trigger": lambda db: _run(
        db.owner, "DROP TRIGGER trg_realms_no_delete ON cairn.realms"
    ),
    "replaced-trigger": lambda db: _run(
        db.owner,
        _trigger_definition(db, "trg_realms_no_delete")
        .replace("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER", 1)
        .replace(" BEFORE DELETE ", " AFTER DELETE ", 1),
    ),
    "added-column": lambda db: _run(
        db.owner, "ALTER TABLE cairn.realms ADD COLUMN note text"
    ),
    "added-rule": lambda db: _run(
        db.owner,
        "CREATE RULE r_realms_also AS ON INSERT TO cairn.realms DO ALSO NOTHING",
    ),
    "added-policy": lambda db: _run(
        db.owner, "CREATE POLICY p_realms ON cairn.realms USING (true)"
    ),
    "cascading-key-from-another-schema": lambda db: _run(
        db,
        "CREATE SCHEMA scratch",
        'CREATE TABLE scratch.child (realm_id text COLLATE "C" '
        "REFERENCES cairn.realms (realm_id) ON DELETE CASCADE)",
    ),
}


@pytest.mark.parametrize("tamper", sorted(_DEFINITION_TAMPERS))
def test_a_definition_that_differs_from_the_pin_is_catalogue_schema_invalid(
    database: PostgresDatabase, store: PostgresStore, tamper: str
) -> None:
    _DEFINITION_TAMPERS[tamper](database)
    assert _code(store) == "catalogue_schema_invalid"


def test_a_disabled_user_trigger_moves_the_digest_and_fails_the_engine_check(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _run(
        database.owner,
        "ALTER TABLE cairn.realms DISABLE TRIGGER trg_realms_no_delete",
    )
    assert _code(store) == "catalogue_schema_invalid"
    assert _engine_code(store) == "postgres_integrity_failed"


def test_a_disabled_foreign_key_trigger_moves_the_digest_and_fails_the_engine_check(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    name = _scalar(
        database,
        "SELECT g.tgname::text FROM pg_catalog.pg_trigger g "
        "JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid "
        "WHERE c.relname = 'audit_scope_index' AND g.tgisinternal LIMIT 1",
    )
    _run(
        database,
        sql.SQL("ALTER TABLE cairn.audit_scope_index DISABLE TRIGGER {}").format(
            sql.Identifier(name)
        ),
    )
    assert _code(store) == "catalogue_schema_invalid"
    assert _engine_code(store) == "postgres_integrity_failed"


# --- Engine checks, with the definition intact ---------------------------------


def test_a_not_valid_constraint_is_postgres_integrity_failed(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """Re-added from its printed definition, which round-trips for this
    constraint. It does not for one with BETWEEN: PostgreSQL prints the
    nested ANDs it parsed and re-parses them flattened, so the digest
    would move (observed on the pinned server)."""
    definition = _scalar(
        database,
        "SELECT pg_catalog.pg_get_constraintdef(oid) FROM pg_catalog.pg_constraint "
        "WHERE conname = 'ck_catalogue_metadata_singleton'",
    )
    _run(
        database.owner,
        "ALTER TABLE cairn.catalogue_metadata DROP CONSTRAINT ck_catalogue_metadata_singleton, "
        f"ADD CONSTRAINT ck_catalogue_metadata_singleton {definition} NOT VALID",
    )
    assert not _scalar(
        database,
        "SELECT convalidated FROM pg_catalog.pg_constraint "
        "WHERE conname = 'ck_catalogue_metadata_singleton'",
    )
    assert _code(store) == "postgres_integrity_failed"


def test_an_invalid_index_is_postgres_integrity_failed(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """An index marked invalid, as a failed CREATE INDEX CONCURRENTLY leaves
    one. ``indisvalid`` is build state, which the definition digest leaves
    out, so the digest still matches the pin and the full verifier reaches
    the engine check, which reports it."""
    index = _scalar(
        database,
        "SELECT c.relname::text FROM pg_catalog.pg_index i "
        "JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'cairn' AND NOT i.indisunique "
        "ORDER BY c.relname LIMIT 1",
    )
    _run(
        database,
        sql.SQL(
            "UPDATE pg_catalog.pg_index SET indisvalid = false "
            "WHERE indexrelid = {}::pg_catalog.regclass"
        ).format(sql.Literal(f"cairn.{index}")),
    )
    assert _engine_code(store) == "postgres_integrity_failed"
    assert _code(store) == "postgres_integrity_failed"


def test_a_dangling_reference_is_foreign_key_failed(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _seed(store)
    _replica(
        database,
        "UPDATE cairn.audit_scope_index SET sequence = 99 WHERE chain_kind = 'realm'",
    )
    assert _code(store) == "foreign_key_failed"


def test_an_orphan_search_row_is_foreign_key_failed(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """Design note 3, decision 17: the engine checks the key from
    cairn_index into cairn, and an orphan search row, which only an
    offline write with the keys held off can leave, is a refused start
    even with custody intact. The anti-join that finds it is that key's."""
    assert verify_store(store, INSTANCE_ID).event_count == 0
    _replica(
        database,
        "INSERT INTO cairn_index.attic_search (payload_id, vector) "
        "VALUES (99, to_tsvector('simple', 'orphan'))",
    )
    assert _engine_code(store) == "foreign_key_failed"
    assert _code(store) == "foreign_key_failed"
    with pg_connect(database.conninfo()) as connection:
        failing = []
        for key in connection.execute(
            postgres_verifier._FOREIGN_KEYS, (list(pg_definition.SCHEMAS),)
        ).fetchall():
            statement = postgres_verifier._anti_join(*key)
            assert statement is not None
            if connection.execute(statement).fetchone() is not None:
                failing.append(key[4])
    assert failing == ["fk_attic_search_payload"]
    _replica(database, "DELETE FROM cairn_index.attic_search")
    assert verify_store(store, INSTANCE_ID).event_count == 0


def test_the_engine_transaction_is_the_stores_role_pinned_and_read_only(
    store: PostgresStore,
) -> None:
    """Read from the open engine transaction itself, and a write is
    refused there by the server."""
    with postgres_verifier._engine_transaction(store) as raw:
        assert raw.execute(
            "SELECT current_user::text, current_setting('transaction_read_only'), "
            "current_setting('transaction_isolation'), current_setting('search_path'), "
            "current_setting('statement_timeout'), current_setting('lock_timeout'), "
            "current_setting('idle_in_transaction_session_timeout'), "
            "current_setting('jit')"
        ).fetchone() == (
            "cairn_app",
            "on",
            "repeatable read",
            "pg_catalog, pg_temp",
            "0",
            "5s",
            "5s",
            "off",
        )
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            raw.execute(
                "INSERT INTO cairn.realms (realm_id, created_at) VALUES ('x', 'y')"
            )


def _renders(listed: str, text: str) -> bool:
    """``text`` is ``listed``, or ``listed``'s template with an integer."""
    if text == listed:
        return True
    head, brace, tail = listed.partition("{}")
    return bool(
        brace
        and len(text) > len(head) + len(tail)
        and text.startswith(head)
        and text.endswith(tail)
        and text[len(head) : len(text) - len(tail)].isdigit()
    )


def _fixed(text: str) -> bool:
    """One of ENGINE_STATEMENTS, a template with its integer filled in."""
    return any(_renders(listed, text) for listed in postgres_verifier.ENGINE_STATEMENTS)


def test_a_template_is_credited_only_with_its_own_text() -> None:
    lock, idle = (
        postgres_verifier._SET_LOCK_TIMEOUT,
        postgres_verifier._SET_IDLE_TIMEOUT,
    )
    assert _renders(lock, lock.format(5000))
    assert not _renders(lock, idle.format(5000))
    assert not _renders(lock, postgres_verifier._BEGIN)
    assert not _renders(lock, lock.format("5s"))
    assert not _renders(lock, lock.format(""))


def test_a_clean_run_sends_the_listed_statements_and_no_other(
    database: PostgresDatabase, store: PostgresStore, engine_texts: list[str]
) -> None:
    """What the engine connections send in a verification and a rebuild,
    recorded on the wire side of psycopg: each text is one of
    ENGINE_STATEMENTS, one of the anti-joins generated from the catalogue's
    own foreign keys, or one the definition digest sends; every listed
    statement and every anti-join was sent."""
    _seed(store)
    verify_store(store, INSTANCE_ID)
    rebuild_scope_index_store(store, INSTANCE_ID)
    with pg_connect(database.conninfo()) as connection:
        keys = connection.execute(
            postgres_verifier._FOREIGN_KEYS, (list(pg_definition.SCHEMAS),)
        ).fetchall()
        anti_joins = set()
        for key in keys:
            statement = postgres_verifier._anti_join(*key)
            assert statement is not None
            anti_joins.add(statement.as_string(connection))
    # 82: the search table's key into cairn (slice 5) is one of them, the
    # semantic index's two (slice 6) follow, recall v2's descriptor tables
    # add three (fact_descriptors to facts, fact_derived_descriptors to
    # facts and to principals), its question vectors one (to facts), and the
    # text hashes one (to facts).
    assert len(anti_joins) == len(keys) == 82
    assert ("cairn_index", "attic_search", "cairn", "attic_payloads") in {
        tuple(key[:4]) for key in keys
    }
    digest_source = Path(pg_definition.__file__).read_text(encoding="utf-8")
    digest_texts = {
        node.value
        for node in ast.walk(ast.parse(digest_source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    # The digest saves each setting it pins with SHOW, a constant name.
    digest_texts |= {f"SHOW {name}" for name, _ in pg_definition._PINNED_SETTINGS}
    others = [
        text
        for text in engine_texts
        if not _fixed(text) and text not in anti_joins and text not in digest_texts
    ]
    assert others == []
    sent = set(engine_texts)
    assert anti_joins <= sent
    # Each listed statement was sent: a template as its own rendering.
    assert [
        listed
        for listed in postgres_verifier.ENGINE_STATEMENTS
        if not any(_renders(listed, text) for text in sent)
    ] == []
    assert all("ONLY" in text for text in anti_joins)


_SQL_START = frozenset(
    {
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "BEGIN",
        "SET",
        "ROLLBACK",
        "COMMIT",
        "LOCK",
        "CREATE",
        "ALTER",
        "DROP",
        "SAVEPOINT",
        "RELEASE",
    }
)


def test_the_modules_own_statements_are_the_listed_ones() -> None:
    """Every SQL text written in the module is one of ENGINE_STATEMENTS, or
    a fragment of the anti-join inside ``_anti_join``; each listed text is
    a distinct module constant; and nothing but ``raw`` executes."""
    source = Path(postgres_verifier.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    anti_join = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_anti_join"
    )
    inside = {id(node) for node in ast.walk(anti_join)}
    texts = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and id(node) not in inside
        and node.value.split(" ", 1)[0] in _SQL_START
    }
    assert texts == set(postgres_verifier.ENGINE_STATEMENTS)
    assert len(postgres_verifier.ENGINE_STATEMENTS) == len(texts)
    receivers = {
        ast.unparse(node.func.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("execute", "executemany", "cursor")
    }
    assert receivers == {"raw"}


# --- The definition comes first ------------------------------------------------


def test_a_catalogue_whose_definition_differs_is_read_no_further(
    database: PostgresDatabase,
    store: PostgresStore,
    engine_texts: list[str],
    store_texts: list[str],
) -> None:
    """A verification and a rebuild both: the engine sends nothing but the
    digest's own catalogue reads, and the store sends nothing that names a
    Cairn object, not its admission, whose write form locks a row of a
    table whose rules are no longer the reviewed ones: only the
    verification's closing sample of its lease, from the server's own
    views. The marker is gone too, and the run still reports the
    definition."""
    _DEFINITION_TAMPERS["added-rule"](database)
    _replica(database, "DELETE FROM cairn.store_marker")
    assert _code(store) == "catalogue_schema_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_schema_invalid"
    assert _beyond_ownership(store_texts) == []
    assert len(store_texts) == 2  # the verification's sample and its reset
    assert postgres_verifier._IDENTITY not in engine_texts
    assert postgres_verifier._FOREIGN_KEYS not in engine_texts
    assert postgres_verifier._TRIGGERS not in engine_texts
    assert not any(text.startswith("SELECT 1 FROM ONLY") for text in engine_texts)
    assert not any(
        "cairn." in text and "pg_catalog" not in text for text in engine_texts
    )


def test_a_policy_on_the_gate_of_a_changed_catalogue_never_runs(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """The security review's probe: row-level security on the gate table,
    with a policy that calls a function advancing a sequence, which a
    rollback does not undo. Neither a verification nor a rebuild calls it."""
    _run(
        database,
        "CREATE SEQUENCE public.probe_calls",
        "CREATE FUNCTION public.probe() RETURNS boolean LANGUAGE sql "
        "SECURITY DEFINER AS $$ SELECT pg_catalog.nextval('public.probe_calls') > 0 $$",
        "GRANT EXECUTE ON FUNCTION public.probe() TO cairn_app",
        "ALTER TABLE cairn.instance_gate ENABLE ROW LEVEL SECURITY",
        "CREATE POLICY probe ON cairn.instance_gate USING (public.probe())",
    )
    assert _code(store) == "catalogue_schema_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_schema_invalid"
    assert _scalar(database, "SELECT is_called FROM public.probe_calls") is False


def test_a_changed_definition_outranks_a_gate_that_cannot_be_locked(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """With the gate table gone the write admission would fail; the
    rebuild reports the definition, which it knew first."""
    _run(database.owner, "DROP TABLE cairn.instance_gate")
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_schema_invalid"
    assert _code(store) == "catalogue_schema_invalid"


# --- Malformed packaging ---------------------------------------------------------


def _manifest_with(tmp_path: Path, change: Callable[[dict[str, Any]], Any]) -> Path:
    real = files("cairn.catalogue.pg").joinpath("manifest.json").read_text("utf-8")
    document = json.loads(real)
    changed = change(document)
    (tmp_path / "manifest.json").write_text(
        changed if isinstance(changed, str) else json.dumps(document),
        encoding="utf-8",
    )
    return tmp_path


_MALFORMED: dict[str, Callable[[dict[str, Any]], Any]] = {
    "not-json": lambda document: "{",
    "no-trigger-section": lambda document: document.pop("triggers"),
    "a-trigger-without-a-name": lambda document: document["triggers"][0].pop("name"),
    "a-trigger-name-that-is-no-text": lambda document: document["triggers"][0].update(
        name=7
    ),
    "no-triggers": lambda document: document["triggers"].clear(),
}


@pytest.mark.parametrize("case", sorted(_MALFORMED))
def test_a_malformed_trigger_section_is_packaged_migrations_invalid(
    store: PostgresStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_texts: list[str],
    store_texts: list[str],
    case: str,
) -> None:
    """The section the engine checks read, which the migration loader does
    not validate: the same code from a verification and from a rebuild,
    and neither an engine connection nor a store transaction is opened,
    nor is the lease sampled: the fault is this installation's own."""
    root = _manifest_with(tmp_path, _MALFORMED[case])
    monkeypatch.setattr(postgres_verifier, "files", lambda _: root)
    assert _code(store) == "packaged_migrations_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "packaged_migrations_invalid"
    assert engine_texts == [] and store_texts == []


def test_malformed_packaging_outranks_a_server_that_cannot_be_reached(
    database: PostgresDatabase,
    store: PostgresStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The packaging is wrong whatever the server says: with the database
    refusing every new connection and every store transaction, the code is
    still the packaging's."""
    root = _manifest_with(tmp_path, _MALFORMED["no-trigger-section"])
    monkeypatch.setattr(postgres_verifier, "files", lambda _: root)

    def refuse(*_: object) -> None:
        raise StoreError("store_connection_lost")

    monkeypatch.setattr(postgres_store, "_send", refuse)
    monkeypatch.setattr(
        postgres_verifier,
        "_connect",
        lambda _: (_ for _ in ()).throw(postgres_verifier.PostgresUnavailable("08001")),
    )
    assert _code(store) == "packaged_migrations_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "packaged_migrations_invalid"


def test_a_malformed_packaged_baseline_is_packaged_migrations_invalid(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse() -> None:
        raise PgMigrationError("invalid_manifest")

    monkeypatch.setattr(postgres_verifier, "load_pg_migration_set", refuse)
    assert _code(store) == "packaged_migrations_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "packaged_migrations_invalid"


# --- One snapshot for a verification ---------------------------------------------


def _changing_before_the_store_reads(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], None]
) -> None:
    """``change`` runs once, with the engine connection, after the engine
    phase has read everything and exported its snapshot, and before the
    store's transaction is opened: where two snapshots would differ."""
    real = postgres_verifier._exported_snapshot
    done: list[bool] = []

    def exporting(raw: Any) -> str:
        snapshot = real(raw)
        if not done:
            done.append(True)
            change(raw)
        return snapshot

    monkeypatch.setattr(postgres_verifier, "_exported_snapshot", exporting)


_LATE_REALM = (
    "INSERT INTO cairn.realms (realm_id, created_at) "
    "VALUES ('late', '2026-08-05T12:00:00.000000Z')"
)


def test_a_verification_reads_the_snapshot_its_engine_checks_read(
    database: PostgresDatabase, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A realm committed by another session between the engine phase and
    the store's transaction is not in what the logical checks read: they
    count the realms of the engine's snapshot, none. The row is there, and
    the next verification, on a later snapshot, finds it: a realm without
    its audit head."""
    _changing_before_the_store_reads(
        monkeypatch, lambda _: _replica(database, _LATE_REALM)
    )
    report = verify_store(store, INSTANCE_ID)
    assert report.realm_count == 0
    assert _scalar(database, "SELECT count(*) FROM cairn.realms") == 1
    with pytest.raises(VerificationError):
        verify_store(store, INSTANCE_ID)


# A definition change that waits for no lock the engine transaction holds.
# One that alters a table the engine phase read (ADD COLUMN, a policy, a
# constraint) cannot be committed at this point at all: it waits for that
# transaction's ACCESS SHARE lock, which is released only when the engine
# connection closes, after the store has adopted the snapshot.
_UNBLOCKED_CHANGES: dict[str, tuple[Callable[[PostgresDatabase], None], str]] = {
    "a-new-table": (
        lambda db: _run(db.owner, "CREATE TABLE cairn.late (id integer)"),
        "catalogue_schema_invalid",
    ),
    "marker": (
        lambda db: _replica(db, "DELETE FROM cairn.store_marker"),
        "application_id_mismatch",
    ),
    "version": (
        lambda db: _replica(
            db, "UPDATE cairn.schema_migrations SET version = 5 WHERE version = 4"
        ),
        "schema_version_mismatch",
    ),
}


@pytest.mark.parametrize("change", sorted(_UNBLOCKED_CHANGES))
def test_a_change_after_the_snapshot_is_found_by_the_closing_check(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """What an owner or a superuser commits to the definition or the
    identity after the snapshot was taken is not in the rows this
    verification read; its closing check reads them again and refuses.
    The next verification names the change."""
    tamper, code = _UNBLOCKED_CHANGES[change]
    _changing_before_the_store_reads(monkeypatch, lambda _: tamper(database))
    assert _code(store) == "catalogue_changed"
    assert _code(store) == code


def test_a_table_the_engine_read_cannot_be_altered_before_the_store_adopts(
    database: PostgresDatabase, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An owner's ALTER TABLE on a table the engine phase read waits for
    the engine transaction: tried with a lock timeout while that
    transaction is open, it is refused, and the verification goes on."""
    refused: list[str] = []

    def alter(_: Any) -> None:
        with pytest.raises(psycopg.errors.LockNotAvailable) as caught:
            _run(
                database.owner,
                "SET LOCAL lock_timeout = '200ms'",
                "ALTER TABLE cairn.realms ADD COLUMN note text",
            )
        refused.append(str(caught.value.sqlstate))

    _changing_before_the_store_reads(monkeypatch, alter)
    assert verify_store(store, INSTANCE_ID).event_count == 0
    assert refused == ["55P03"]


def test_each_run_has_an_engine_phase_and_a_closing_check(
    store: PostgresStore, engine_texts: list[str]
) -> None:
    verify_store(store, INSTANCE_ID)
    assert engine_texts.count(postgres_verifier._BEGIN) == 2
    assert engine_texts.count(postgres_verifier._EXPORT_SNAPSHOT) == 1
    engine_texts.clear()
    rebuild_scope_index_store(store, INSTANCE_ID)
    # The rebuild adopts no snapshot: its write is READ COMMITTED.
    assert engine_texts.count(postgres_verifier._BEGIN) == 2
    assert postgres_verifier._EXPORT_SNAPSHOT not in engine_texts


def _close_and_wait(database: PostgresDatabase, raw: Any) -> None:
    """Closes ``raw`` and returns once its backend has ended. ``close()``
    returns at once; the server ends the backend, and with it the backend's
    transaction, only when that backend next runs, which on a loaded
    machine can be after the next statement elsewhere."""
    pid = int(raw.info.backend_pid)
    raw.close()
    # The connection attempt and each read are bounded on the client, so a
    # stalled server fails this rather than hanging it.
    with served.probing(database, "backend") as admin:
        deadline = time.monotonic() + 10
        while served.probe(
            admin,
            f"SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid = {pid}",
            "backend",
        ):
            assert time.monotonic() < deadline, "the engine backend did not end"
            time.sleep(0.01)


def test_an_engine_transaction_ended_before_the_store_adopts_it_is_unavailable(
    database: PostgresDatabase, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exported snapshot lives as long as the transaction that exported
    it. With that gone the store's admission is refused by the server, and
    nothing is verified against some other snapshot."""
    _changing_before_the_store_reads(
        monkeypatch, lambda raw: _close_and_wait(database, raw)
    )
    assert _code(store) == "catalogue_unavailable"
    assert verify_store(store, INSTANCE_ID).event_count == 0


def test_a_snapshot_that_cannot_be_exported_is_unavailable(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        postgres_verifier, "_EXPORT_SNAPSHOT", "SELECT pg_catalog.no_such_function()"
    )
    assert _code(store) == "catalogue_unavailable"


# --- The closing check -----------------------------------------------------------


def _changing_after_the_engine_checks(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]
) -> None:
    """``change`` runs once, after the engine checks have been reported
    clean and before the logical checks: inside the window the two
    snapshots leave."""
    real = postgres_verifier.check_engine
    done: list[bool] = []

    def checking(connection: Any) -> None:
        real(connection)
        if not done:
            done.append(True)
            change()

    monkeypatch.setattr(postgres_verifier, "check_engine", checking)


def _unvalidate_a_constraint(database: PostgresDatabase) -> None:
    """As ``test_a_not_valid_constraint_is_postgres_integrity_failed`` does:
    the digest stays the pinned one, the validated flag does not."""
    definition = _scalar(
        database,
        "SELECT pg_catalog.pg_get_constraintdef(oid) FROM pg_catalog.pg_constraint "
        "WHERE conname = 'ck_catalogue_metadata_singleton'",
    )
    _run(
        database.owner,
        "ALTER TABLE cairn.catalogue_metadata DROP CONSTRAINT ck_catalogue_metadata_singleton, "
        f"ADD CONSTRAINT ck_catalogue_metadata_singleton {definition} NOT VALID",
    )


def _invalidate_an_index(database: PostgresDatabase) -> None:
    _run(
        database,
        "UPDATE pg_catalog.pg_index SET indisvalid = false WHERE indexrelid = ("
        "SELECT i.indexrelid FROM pg_catalog.pg_index i "
        "JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'cairn' AND NOT i.indisunique ORDER BY c.relname LIMIT 1)",
    )


_LATE_CHANGES: dict[str, Callable[[PostgresDatabase], None]] = {
    "definition": _DEFINITION_TAMPERS["added-column"],
    # The security review's probe: rows hidden from cairn_app by a policy
    # an owner adds once the engine connection has closed.
    "policy": _DEFINITION_TAMPERS["added-policy"],
    # State the digest leaves out: the flags are read again at the close.
    "unvalidated-constraint": _unvalidate_a_constraint,
    "invalid-index": _invalidate_an_index,
    "marker": lambda db: _replica(db, "DELETE FROM cairn.store_marker"),
    "version": lambda db: _replica(
        db, "UPDATE cairn.schema_migrations SET version = 5 WHERE version = 4"
    ),
}


@pytest.mark.parametrize("change", sorted(_LATE_CHANGES))
def test_a_change_during_a_verification_is_catalogue_changed(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """After the store adopted the snapshot and the engine connection
    closed, nothing holds a lock for the engine: the change commits, the
    logical checks run under it, and the closing check refuses the run."""
    _changing_after_the_engine_checks(
        monkeypatch, lambda: _LATE_CHANGES[change](database)
    )
    assert _code(store) == "catalogue_changed"


def test_rows_hidden_by_a_policy_added_during_a_verification_do_not_verify(
    database: PostgresDatabase, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A realm without its audit head fails a verification. An owner who
    hides that row from cairn_app with a row-level policy, once the engine
    connection has closed, gets no clean report."""
    _replica(database, _LATE_REALM)
    assert _code(store) == "audit_head_invalid"

    def hide() -> None:
        _run(
            database.owner,
            "ALTER TABLE cairn.realms ENABLE ROW LEVEL SECURITY",
            "CREATE POLICY hide ON cairn.realms USING (realm_id <> 'late')",
        )

    _changing_after_the_engine_checks(monkeypatch, hide)
    assert _code(store) == "catalogue_changed"
    assert _code(store) == "catalogue_schema_invalid"


@pytest.mark.parametrize("change", sorted(_LATE_CHANGES))
def test_a_change_during_a_rebuild_is_catalogue_changed_and_nothing_is_committed(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _seed(store)
    with store.write() as connection:
        connection.execute("DELETE FROM audit_scope_index")
        connection.commit()
    _changing_after_the_engine_checks(
        monkeypatch, lambda: _LATE_CHANGES[change](database)
    )
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_changed"
    assert _scalar(database, "SELECT count(*) FROM cairn.audit_scope_index") == 0


def _losing_the_server_after_the_engine_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_: object) -> None:
        raise postgres_verifier.PostgresUnavailable("08001")

    _changing_after_the_engine_checks(
        monkeypatch, lambda: monkeypatch.setattr(postgres_verifier, "_connect", refuse)
    )


def test_a_closing_check_that_cannot_connect_is_unavailable_not_changed(
    database: PostgresDatabase, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing was shown to have changed: the code is the one a server
    that cannot be reached gets everywhere else, and a rebuild commits
    nothing."""
    _seed(store)
    with store.write() as connection:
        connection.execute("DELETE FROM audit_scope_index")
        connection.commit()
    _losing_the_server_after_the_engine_checks(monkeypatch)
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"
    assert _scalar(database, "SELECT count(*) FROM cairn.audit_scope_index") == 0


def test_a_verification_whose_closing_check_cannot_connect_is_unavailable(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _losing_the_server_after_the_engine_checks(monkeypatch)
    assert _code(store) == "catalogue_unavailable"


@pytest.mark.parametrize("reading", ["definition_digest", "_identity", "_state_code"])
def test_a_closing_check_that_cannot_read_is_unavailable_not_changed(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
) -> None:
    """Each of the three closing readings, failing on the server."""
    _seed(store)
    with store.write() as connection:
        connection.execute("DELETE FROM audit_scope_index")
        connection.commit()
    real = getattr(postgres_verifier, reading)

    def failing(raw: Any, *rest: Any) -> Any:
        raw.execute("SELECT 1 FROM cairn.no_such_table")
        return real(raw, *rest)

    _changing_after_the_engine_checks(
        monkeypatch, lambda: monkeypatch.setattr(postgres_verifier, reading, failing)
    )
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"
    assert _scalar(database, "SELECT count(*) FROM cairn.audit_scope_index") == 0


def test_a_change_already_read_at_the_close_outranks_a_later_reading_that_fails(
    database: PostgresDatabase, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker is gone, which the closing check reads, and then its
    flags reading fails: the change it has read is what it reports."""
    real = postgres_verifier._state_code

    def failing(raw: Any, *rest: Any) -> Any:
        raw.execute("SELECT 1 FROM cairn.no_such_table")
        return real(raw, *rest)

    def late() -> None:
        _LATE_CHANGES["marker"](database)
        monkeypatch.setattr(postgres_verifier, "_state_code", failing)

    _changing_after_the_engine_checks(monkeypatch, late)
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_changed"


# --- A reading of the engine phase that does not finish ---------------------------

_READINGS = {
    "definition_digest": ("schema_migrations", "migration_history_invalid"),
    "_identity": ("schema_migrations", "migration_history_invalid"),
    "_engine_code": ("facts", "postgres_integrity_failed"),
}


def _interrupted(
    monkeypatch: pytest.MonkeyPatch,
    database: PostgresDatabase,
    reading: str,
    how: str,
) -> list[str | None]:
    """``reading`` runs into a real lock, a statement timeout, the end of its
    session, or a missing table. Returned: the SQLSTATE of each failure."""
    real = getattr(postgres_verifier, reading)
    states: list[str | None] = []

    def failing(raw: Any, *rest: Any) -> Any:
        with pg_connect(database.conninfo()) as admin:
            try:
                if how == "lock":
                    table = _READINGS[reading][0]
                    admin.execute(f"LOCK TABLE cairn.{table} IN ACCESS EXCLUSIVE MODE")
                    raw.execute("SET LOCAL lock_timeout = 200")
                    return real(raw, *rest)
                if how == "statement":
                    raw.execute("SET LOCAL statement_timeout = 50")
                    raw.execute("SELECT pg_catalog.pg_sleep(5)")
                elif how == "session":
                    raw.execute(
                        "SELECT pg_catalog.pg_terminate_backend("
                        "pg_catalog.pg_backend_pid())"
                    )
                raw.execute("SELECT 1 FROM cairn.no_such_table")
            except psycopg.Error as error:
                states.append(error.sqlstate)
                raise
            finally:
                admin.rollback()

    monkeypatch.setattr(postgres_verifier, reading, failing)
    return states


def _codes(store: PostgresStore) -> list[str]:
    """What a verification and a rebuild report."""
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    return [_code(store), caught.value.code]


@pytest.mark.parametrize("reading", sorted(_READINGS))
@pytest.mark.parametrize(
    ("how", "state"), [("lock", "55P03"), ("statement", "57014"), ("session", "57P01")]
)
def test_an_engine_reading_that_does_not_finish_is_catalogue_unavailable(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
    how: str,
    state: str,
) -> None:
    _seed(store)
    states = _interrupted(monkeypatch, database, reading, how)
    assert _codes(store) == ["catalogue_unavailable"] * 2
    assert states == [state] * 2


@pytest.mark.parametrize("reading", sorted(_READINGS))
def test_an_engine_reading_the_server_refuses_is_still_a_finding(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
) -> None:
    """A control: only a reading that did not finish is unavailable."""
    _seed(store)
    states = _interrupted(monkeypatch, database, reading, "refused")
    assert _codes(store) == [_READINGS[reading][1]] * 2
    assert states == ["42P01"] * 2


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (_LATE_CHANGES["marker"], "application_id_mismatch"),
        (_invalidate_an_index, "postgres_integrity_failed"),
    ],
    ids=["an-earlier-reading", "the-same-reading"],
)
def test_damage_found_before_a_lock_timeout_goes_first(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[PostgresDatabase], None],
    code: str,
) -> None:
    """The foreign-key checks wait for ``facts`` in vain; what was read before
    them is damaged."""
    _seed(store)
    _interrupted(monkeypatch, database, "_engine_code", "lock")
    assert _code(store) == "catalogue_unavailable"
    damage(database)
    assert _codes(store) == [code] * 2


@pytest.mark.parametrize("how", ["lock", "statement", "session"])
def test_damage_goes_before_an_identity_that_could_not_be_read(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """The engine checks still run after the first two, and not after the end
    of the session."""
    _seed(store)
    _invalidate_an_index(database)
    _interrupted(monkeypatch, database, "_identity", how)
    code = "catalogue_unavailable" if how == "session" else "postgres_integrity_failed"
    assert _codes(store) == [code] * 2


def _ended_after(
    monkeypatch: pytest.MonkeyPatch, database: PostgresDatabase, reading: str
) -> list[int]:
    """The server ends the session once ``reading`` has returned, before its
    savepoint is released. Returned: the backend of each."""
    real = getattr(postgres_verifier, reading)
    ended: list[int] = []

    def ending(raw: Any, *rest: Any) -> Any:
        value = real(raw, *rest)
        pid = int(raw.info.backend_pid)
        _run(database, f"SELECT pg_catalog.pg_terminate_backend({pid}, 10000)")
        ended.append(pid)
        return value

    monkeypatch.setattr(postgres_verifier, reading, ending)
    return ended


@pytest.mark.parametrize(
    ("reading", "damage", "code"),
    [
        (
            "definition_digest",
            _DEFINITION_TAMPERS["added-column"],
            "catalogue_schema_invalid",
        ),
        ("_identity", _LATE_CHANGES["marker"], "application_id_mismatch"),
        ("_engine_code", _invalidate_an_index, "postgres_integrity_failed"),
    ],
    ids=["definition", "identity", "engine"],
)
def test_a_finding_stands_when_the_connection_ends_after_its_reading(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
    damage: Callable[[PostgresDatabase], None],
    code: str,
) -> None:
    """And what was not a finding is unread: nothing passes on it."""
    _seed(store)
    ended = _ended_after(monkeypatch, database, reading)
    assert _codes(store) == ["catalogue_unavailable"] * 2
    damage(database)
    assert _codes(store) == [code] * 2
    assert len(ended) == 4


@pytest.mark.parametrize(
    ("reading", "change"),
    [
        ("definition_digest", "definition"),
        ("_identity", "marker"),
        ("_state_code", "invalid-index"),
    ],
)
@pytest.mark.parametrize("changed", [True, False], ids=["changed", "unchanged"])
def test_a_change_read_at_the_close_stands_when_the_connection_ends_after_it(
    database: PostgresDatabase,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
    change: str,
    changed: bool,
) -> None:
    _seed(store)

    def late() -> None:
        if changed:
            _LATE_CHANGES[change](database)
        _ended_after(monkeypatch, database, reading)

    _changing_after_the_engine_checks(monkeypatch, late)
    code = "catalogue_changed" if changed else "catalogue_unavailable"
    assert _code(store) == code


# --- The anti-join reads each table alone ----------------------------------------


def test_a_parent_row_in_an_inheriting_table_does_not_satisfy_a_key(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """PostgreSQL's own foreign-key check reads ONLY the referenced table.
    A row of a table that inherits from it is no parent: the reference is
    dangling, and the engine checks, run directly since the inheritance
    moves the digest, say so."""
    _run(
        database,
        "CREATE TABLE cairn.probe_parent (id integer PRIMARY KEY)",
        "CREATE TABLE cairn.probe_heir () INHERITS (cairn.probe_parent)",
        "CREATE TABLE cairn.probe_child "
        "(id integer REFERENCES cairn.probe_parent (id))",
        "GRANT SELECT ON cairn.probe_parent, cairn.probe_heir, cairn.probe_child "
        "TO cairn_app",
        "INSERT INTO cairn.probe_heir (id) VALUES (1)",
    )
    assert _engine_code(store) == ""
    _replica(database, "INSERT INTO cairn.probe_child (id) VALUES (1)")
    assert _engine_code(store) == "foreign_key_failed"


def test_an_unreachable_server_is_catalogue_unavailable(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_: object) -> None:
        raise postgres_verifier.PostgresUnavailable("08001")

    monkeypatch.setattr(postgres_verifier, "_connect", refuse)
    assert _code(store) == "catalogue_unavailable"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"


def test_a_store_failure_during_the_engine_check_has_a_closed_code(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_: object) -> None:
        raise StoreError("the engine check could not run")

    monkeypatch.setattr(postgres_verifier, "check_engine", refuse)
    assert _code(store) == "catalogue_invalid"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"


def test_rebuild_refuses_a_held_lease_and_succeeds_after_release(
    catalogue: Catalogue,
) -> None:
    catalogue.create("c", INSTANCE_ID, NOW)
    config = served.configured(catalogue, "c", INSTANCE_ID)
    assert catalogue.verify("c", INSTANCE_ID).event_count == 0
    with pytest.raises(VerificationError) as caught:
        _rebuild_scope_index(config)
    assert caught.value.code == "catalogue_unavailable"
    catalogue.hand_over("c")
    assert _rebuild_scope_index(config).event_count == 0


# --- Ownership at the end of a run (plan slice 4, Task A3 Step 5) -------------------


def _end_lease(database: PostgresDatabase, leases: pg_catalogue.Leases) -> None:
    """Terminates the backend of the database's lease and waits for it."""
    pid = leases.lease(database.app.login()).ownership.pid
    with pg_connect(database.conninfo(), autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        for _ in range(500):
            if not admin.execute(
                "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
            ).fetchone():
                return
            threading.Event().wait(0.01)
    raise AssertionError("the lease backend did not end")


_OWNER_CHANGE = "CREATE INDEX probe_created ON cairn.realms (created_at)"


def test_a_finding_of_a_run_that_lost_its_lease_is_discarded(
    database: PostgresDatabase,
    store: PostgresStore,
    postgres_leases: pg_catalogue.Leases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease ends and the definition then changes, as a migration by
    the next owner would change it. The engine phase refuses the catalogue
    early, as ``catalogue_schema_invalid``; the run reports
    ``catalogue_unavailable``, since it was not the owner and what it read
    proves no damage. Without the closing check the finding stands."""
    _end_lease(database, postgres_leases)
    _run(database.owner, _OWNER_CHANGE)
    assert _code(store) == "catalogue_unavailable"
    monkeypatch.setattr(postgres_verifier, "confirm_owned", lambda target: None)
    assert _code(store) == "catalogue_schema_invalid"


def test_an_owner_reports_the_same_change_as_a_finding(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    _run(database.owner, _OWNER_CHANGE)
    assert _code(store) == "catalogue_schema_invalid"


_PLANTED = (
    "CREATE FUNCTION cairn.never(pg_catalog.oid, integer) RETURNS boolean "
    "LANGUAGE sql AS 'SELECT false'",
    "CREATE OPERATOR cairn.= (LEFTARG = pg_catalog.oid, RIGHTARG = integer, "
    "FUNCTION = cairn.never)",
    "CREATE FUNCTION cairn.never(text, text) RETURNS boolean "
    "LANGUAGE sql AS 'SELECT false'",
    "CREATE OPERATOR cairn.= (LEFTARG = text, RIGHTARG = text, FUNCTION = cairn.never)",
)


def test_an_operator_planted_in_the_schema_cannot_answer_for_the_lease(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """The security review's demonstration: operators in ``cairn`` for the
    very types the lease's comparisons use, which say "not equal". The
    closing check resolves none of them, so the tampering is reported as
    what it is and not as an unavailable catalogue; nor do they fence an
    owner out of its own catalogue."""
    _run(database, *_PLANTED)
    assert _code(store) == "catalogue_schema_invalid"
    assert store.owned_now()
    with store.write() as connection:
        assert connection.still_owned()  # type: ignore[attr-defined]


def test_a_run_fenced_at_its_outset_is_unavailable(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """The gate names another owner although the lease is held, which no
    Cairn process brings about: a verification and a rebuild both give
    their own code, not the store's exception."""
    _run(
        database,
        "SET LOCAL session_replication_role = replica",
        "UPDATE cairn.instance_gate SET epoch = epoch + 5",
    )
    assert _code(store) == "catalogue_unavailable"
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"


def test_a_clean_report_of_a_run_that_lost_its_lease_midway_is_discarded(
    database: PostgresDatabase,
    store: PostgresStore,
    postgres_leases: pg_catalogue.Leases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease ends during the logical checks, which read a snapshot
    taken while it was held and so finish cleanly."""
    from cairn.catalogue import verification

    real = verification._verify_identity

    def losing(connection: Any, instance_id: Any) -> int:
        _end_lease(database, postgres_leases)
        return real(connection, instance_id)

    monkeypatch.setattr(verification, "_verify_identity", losing)
    assert _code(store) == "catalogue_unavailable"


def test_a_damaged_gate_does_not_hide_a_finding_from_an_owner(
    database: PostgresDatabase, store: PostgresStore
) -> None:
    """The closing check asks for the lease, not for the gate row: an
    owner whose gate table is gone still reports what is wrong."""
    _run(database.owner, "DROP TABLE cairn.instance_gate")
    assert _code(store) == "catalogue_schema_invalid"


def test_a_rebuild_that_lost_its_lease_before_its_commit_changes_nothing(
    database: PostgresDatabase,
    store: PostgresStore,
    postgres_leases: pg_catalogue.Leases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cairn.catalogue import verification

    _seed(store)
    rows = "SELECT count(*) FROM cairn.audit_scope_index"
    before = _scalar(database, rows)
    assert before > 0
    _replica(database, "DELETE FROM cairn.audit_scope_index")
    real = verification._confirm_unchanged

    def losing(connection: Any) -> None:
        real(connection)
        _end_lease(database, postgres_leases)

    monkeypatch.setattr(verification, "_confirm_unchanged", losing)
    with pytest.raises(VerificationError) as caught:
        rebuild_scope_index_store(store, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"
    assert _scalar(database, rows) == 0
    # And the gate is free again: the rebuild rolled back.
    with pg_connect(database.app.conninfo()) as session:
        session.execute("SET lock_timeout = 300")
        session.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")


def test_a_healthy_rebuild_commits_on_a_pool_of_one(
    database: PostgresDatabase, postgres_leases: pg_catalogue.Leases
) -> None:
    """Its closing sample runs on the write connection it already holds:
    it takes no second connection and does not wait for its own gate."""
    single = PostgresStore(
        database.app.login(),
        lease=postgres_leases.lease(database.app.login()),
        max_connections=1,
        statement_timeout_ms=2000,
        lock_timeout_ms=2000,
    )
    try:
        _seed(single)
        assert rebuild_scope_index_store(single, INSTANCE_ID).event_count == 2
        assert verify_store(single, INSTANCE_ID).event_count == 2
    finally:
        single.close()


# --- Custody of the Attic (slice 5, PR 5.2; design note 2) -------------------------
#
# The custody fixture of test_verification.py, written through the authority:
# an exact record with its one outbox entry (pending) and an external record
# with no copy. Each case changes it through ``catalogue.tamper`` in the
# narrowest mode that writes the state, and asserts the one code the plan's
# "Custody states" precedence gives: the outbox phase, then a payload for an
# external record, a damaged payload, duplicate entries, the two copies
# disagreeing, custody lost.

_PAYLOAD = _EVIDENCE_PAYLOAD
# The same length, other bytes.
_OTHER = b"THE BUILD LOG"
assert len(_OTHER) == len(_PAYLOAD) and _OTHER != _PAYLOAD
_MIB = 1_048_576
_ATTIC_INSERT = (
    "INSERT INTO attic_payloads (evidence_id, payload, digest) VALUES (?, ?, ?)"
)
_UNQUEUE: Step = ("DELETE FROM evidence_outbox", ())
_ATTIC_DIGEST = ("attic_payloads", "ck_attic_payloads_digest")
_ATTIC_PAYLOAD = ("attic_payloads", "ck_attic_payloads_payload")
_OUTBOX_PAYLOAD = ("evidence_outbox", "ck_evidence_outbox_payload")
_OUTBOX_WORK_ID = ("evidence_outbox", "ck_evidence_outbox_work_id")

# One tamper block: its mode's check (None for ``ordinary``) and its steps.
type Block = tuple[tuple[str, str] | None, tuple[Step, ...]]


def _sha(payload: bytes) -> bytes:
    return hashlib.sha256(payload).digest()


def _copy(
    evidence_id: Any = _EXACT_EVIDENCE_ID,
    payload: bytes = _PAYLOAD,
    digest: bytes | None = None,
) -> Step:
    """A payload row; its digest the bytes' own unless one is given."""
    return (
        _ATTIC_INSERT,
        (str(evidence_id), payload, _sha(payload) if digest is None else digest),
    )


def _entry(**changes: object) -> Step:
    """An outbox entry agreeing with the exact record unless changed."""
    return _row("evidence_outbox", _INTACT_EVIDENCE_OUTBOX, **changes)


def _record(evidence_id: Any, payload: bytes = _PAYLOAD) -> Step:
    """Another exact record, of the fixture's assertion, for ``payload``."""
    return _row(
        "evidence_records",
        _INTACT_EXACT_EVIDENCE,
        evidence_id=str(evidence_id),
        payload_digest=_sha(payload),
        payload_length=len(payload),
    )


def _ordinary(*steps: Step) -> Block:
    return (None, steps)


def _unchecked(check: tuple[str, str], *steps: Step) -> Block:
    return (check, steps)


@pytest.fixture
def custody(catalogue: Catalogue) -> Callable[[str], CairnConfig]:
    return _copier(catalogue, "custody-source", _seed_custody_catalogue)


def _apply(catalogue: Catalogue, config: CairnConfig, blocks: list[Block]) -> None:
    for check, steps in blocks:
        _tamper(
            catalogue,
            config,
            "ordinary" if check is None else "unchecked",
            steps,
            check=check,
        )


def _verified(catalogue: Catalogue, config: CairnConfig) -> Any:
    return catalogue.verify(config.paths.data.name, INSTANCE_ID)


def _finding(catalogue: Catalogue, config: CairnConfig) -> VerificationError:
    with pytest.raises(VerificationError) as caught:
        _verified(catalogue, config)
    return caught.value


@pytest.mark.parametrize(
    "reason", [b"valid text", b"\xff"], ids=["control", "invalid-utf8"]
)
def test_postgres_undecodable_reason_does_not_mask_a_memory_reference(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    reason: bytes,
) -> None:
    config = custody("unreadable-disagreement-reason")
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            _row(
                "memory_disagreements",
                {
                    "relationship_id": str(_TAMPER_ID),
                    "realm_id": "local",
                    "scope_segments": _SEGMENTS,
                    "left_fact_id": str(_SOURCE_FACT_ID),
                    "right_fact_id": str(_PROMOTED_FACT_ID),
                    "classification": "public",
                    "principal_id": str(_CUSTODY_AGENT_ID),
                    "reason": reason,
                    "recorded_at": _LATER,
                    "mutation_id": str(_SECOND_TAMPER_ID),
                },
            ),
        ),
    )

    # A public disagreement cannot name internal facts.
    assert _finding(catalogue, config).code == "memory_reference_invalid"


@pytest.mark.parametrize(
    "segments",
    ['[ {"id":"job-1","kind":"job"}]', "[1]"],
    ids=["not-canonical", "no-scope-path"],
)
def test_a_corrupt_disagreement_scope_is_the_memory_phases_own(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig], segments: str
) -> None:
    config = custody("corrupt-disagreement-scope")
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            _row(
                "memory_disagreements",
                {
                    "relationship_id": str(_TAMPER_ID),
                    "realm_id": "local",
                    "scope_segments": segments,
                    "left_fact_id": str(_SOURCE_FACT_ID),
                    "right_fact_id": str(_PROMOTED_FACT_ID),
                    "classification": "internal",
                    "principal_id": str(_CUSTODY_AGENT_ID),
                    "reason": b"accounts differ",
                    "recorded_at": _LATER,
                    "mutation_id": str(_SECOND_TAMPER_ID),
                },
            ),
        ),
    )

    assert _finding(catalogue, config).code == "memory_value_invalid"


# Every row of "Custody states", by record, outbox entries and payload row:
# the blocks that write it over the fixture, and the code (None: intact) and
# the outbox depth an intact one reports.
_STATES: dict[str, tuple[list[Block], str | None]] = {
    # Intact.
    "exact-one-entry-no-row-pending": ([], None),
    "exact-no-entry-one-row-delivered": ([_ordinary(_UNQUEUE, _copy())], None),
    "exact-entry-and-equal-row-imported": ([_ordinary(_copy())], None),
    "external-no-entry-no-row": (
        [_ordinary(_row("evidence_records", _INTACT_EVIDENCE))],
        None,
    ),
    # Through the whole verifier the disagreeing pair is a damaged row: two
    # copies that both pass their own checks share the record's digest.
    "exact-entry-and-row-of-other-bytes": (
        [_ordinary(_copy(payload=_OTHER))],
        "custody_payload_invalid",
    ),
    "exact-no-entry-no-row-lost": ([_ordinary(_UNQUEUE)], "custody_payload_missing"),
    "exact-damaged-entry-no-row": (
        [_ordinary(_UNQUEUE, _entry(payload=_OTHER))],
        "custody_outbox_invalid",
    ),
    "exact-damaged-entry-intact-row": (
        [_ordinary(_UNQUEUE, _entry(payload=_OTHER), _copy())],
        "custody_outbox_invalid",
    ),
    "exact-two-entries-no-row": (
        [_ordinary(_entry())],
        "custody_outbox_duplicate",
    ),
    "exact-two-entries-intact-row": (
        [_ordinary(_entry(), _copy())],
        "custody_outbox_duplicate",
    ),
    "exact-row-of-other-bytes": (
        [_ordinary(_UNQUEUE, _copy(payload=_OTHER))],
        "custody_payload_invalid",
    ),
    "exact-row-of-another-length": (
        [_ordinary(_UNQUEUE, _copy(payload=_PAYLOAD + b"!"))],
        "custody_payload_invalid",
    ),
    "exact-row-whose-digest-is-not-its-bytes": (
        [_ordinary(_UNQUEUE, _copy(digest=_sha(_OTHER)))],
        "custody_payload_invalid",
    ),
    "exact-row-whose-digest-is-short": (
        [
            _ordinary(_UNQUEUE),
            _unchecked(_ATTIC_DIGEST, _copy(digest=_sha(_PAYLOAD)[:31])),
        ],
        "custody_payload_invalid",
    ),
    "external-one-entry": (
        [_ordinary(_entry(evidence_id=str(_EXTERNAL_EVIDENCE_ID)))],
        "custody_outbox_invalid",
    ),
    "external-one-row": (
        [_ordinary(_copy(evidence_id=_EXTERNAL_EVIDENCE_ID))],
        "custody_payload_unexpected",
    ),
}


@pytest.mark.parametrize("state", sorted(_STATES))
def test_each_custody_state_gives_its_verdict(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig], state: str
) -> None:
    blocks, code = _STATES[state]
    config = custody(f"custody-state-{state}")
    _apply(catalogue, config, blocks)
    if code is None:
        # The fixture's entry stays queued unless the state removed it.
        delivered = state == "exact-no-entry-one-row-delivered"
        assert _verified(catalogue, config).evidence_outbox_depth == (
            0 if delivered else 1
        )
    else:
        assert _finding(catalogue, config).code == code


# Overlapping states, each of two failures: only the precedence's code.
_OVERLAPS: dict[str, tuple[list[Block], str]] = {
    "damaged-row-before-an-unexpected-one": (
        [
            _ordinary(
                _UNQUEUE,
                _copy(payload=_OTHER),
                _copy(evidence_id=_EXTERNAL_EVIDENCE_ID),
            )
        ],
        "custody_payload_unexpected",
    ),
    "unexpected-row-before-a-damaged-one": (
        [
            _ordinary(
                _UNQUEUE,
                _copy(evidence_id=_EXTERNAL_EVIDENCE_ID),
                _copy(payload=_OTHER),
            )
        ],
        "custody_payload_unexpected",
    ),
    "damaged-entry-and-an-unexpected-row": (
        [
            _ordinary(
                _UNQUEUE,
                _entry(payload=_OTHER),
                _copy(evidence_id=_EXTERNAL_EVIDENCE_ID),
            )
        ],
        "custody_outbox_invalid",
    ),
    "damaged-row-and-two-entries": (
        [_ordinary(_entry(), _copy(payload=_OTHER))],
        "custody_payload_invalid",
    ),
    "two-entries-and-a-record-lost": (
        [_ordinary(_entry(), _record(_SECOND_TAMPER_ID))],
        "custody_outbox_duplicate",
    ),
    "damaged-row-and-a-record-lost": (
        [_ordinary(_UNQUEUE, _copy(payload=_OTHER), _record(_SECOND_TAMPER_ID))],
        "custody_payload_invalid",
    ),
    "unexpected-row-and-a-record-lost": (
        [_ordinary(_UNQUEUE, _copy(evidence_id=_EXTERNAL_EVIDENCE_ID))],
        "custody_payload_unexpected",
    ),
}


@pytest.mark.parametrize("overlap", sorted(_OVERLAPS))
def test_overlapping_custody_failures_give_the_precedences_code(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig], overlap: str
) -> None:
    blocks, code = _OVERLAPS[overlap]
    config = custody(f"custody-overlap-{overlap}")
    _apply(catalogue, config, blocks)
    assert _finding(catalogue, config).code == code


@pytest.mark.parametrize("differs", [False, True], ids=["equal", "differing"])
def test_check_four_compares_the_two_copies_byte_for_byte(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig], differs: bool
) -> None:
    """The pair that differs is unreachable through the whole verifier
    without a SHA-256 collision (a differing copy fails its own checks
    first, above), so check 4 is run alone, in a read of the store, on a
    pair whose stored copy is other bytes of the same length."""
    config = custody(f"custody-check-four-{differs}")
    _apply(
        catalogue, config, [_ordinary(_copy(payload=_OTHER if differs else _PAYLOAD))]
    )
    with catalogue.store(config.paths.data.name).read() as connection:
        if differs:
            with pytest.raises(VerificationError) as caught:
                verification._verify_copies_agree(connection)
            assert caught.value.code == "custody_copies_disagree"
        else:
            verification._verify_copies_agree(connection)


def test_the_whole_verifier_runs_check_four_on_the_imported_pair(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check 4 cannot fail through the whole verifier (above), so that it
    runs there is shown by its calls, on the state it judges: an equal
    imported pair, which it passes."""
    config = custody("custody-check-four-runs")
    _apply(catalogue, config, [_ordinary(_copy())])
    calls: list[object] = []
    original = verification._verify_copies_agree

    def counted(connection: Any) -> None:
        calls.append(connection)
        original(connection)

    monkeypatch.setattr(verification, "_verify_copies_agree", counted)
    assert _verified(catalogue, config).evidence_outbox_depth == 1
    assert len(calls) == 1


# --- What the paged reads fetch ----------------------------------------------------


class _Ranges:
    """Each payload range a run fetched: the bounds the store sent, decoded
    from the wire, and the keys the range returned, from the product's own
    range reads wrapped."""

    def __init__(self, sent: catalogue_scan.Sent, table: str) -> None:
        self.sent = sent
        self.table = table
        self.fetched: list[tuple[object, ...]] = []

    def bounds(self) -> list[tuple[object, object]]:
        key = "id" if self.table == "attic_payloads" else "work_id"
        columns = "id, payload, digest" if key == "id" else "work_id, payload"
        first = to_numbered(
            f"SELECT {columns} FROM {self.table} WHERE {key} <= ? ORDER BY {key}"
        )[0]
        later = to_numbered(
            f"SELECT {columns} FROM {self.table} "
            f"WHERE {key} > ? AND {key} <= ? ORDER BY {key}"
        )[0]
        found: list[tuple[object, object]] = []
        for text, values in self.sent.statements:
            decoded = [self._decoded(value) for value in values]
            if text == first:
                found.append((None, decoded[0]))
            elif text == later:
                found.append((decoded[0], decoded[1]))
        return found

    def _decoded(self, value: bytes) -> object:
        if self.table == "attic_payloads":
            return int.from_bytes(value, "big", signed=True)
        return value.decode("utf-8")

    def pages(self) -> int:
        """How many metadata pages the run read."""
        return sum(
            1
            for text, _ in self.sent.statements
            if text.startswith("SELECT ")
            and "count(*)" not in text
            and f"FROM {self.table} " in text
            and "octet_length(payload)" in text
        )


def _spied(monkeypatch: pytest.MonkeyPatch, ranges: _Ranges) -> None:
    name = "_attic_range" if ranges.table == "attic_payloads" else "_outbox_range"
    original = getattr(verification, name)

    def fetching(connection: Any, span: Any) -> Any:
        fetched = original(connection, span)
        ranges.fetched.append(tuple(fetched))
        return fetched

    monkeypatch.setattr(verification, name, fetching)


def _keys(catalogue: Catalogue, config: CairnConfig, sql_text: str) -> list[Any]:
    with catalogue.tamper(config.paths.data.name) as connection:
        return [row[0] for row in connection.execute(sql_text).fetchall()]


def _crossing_attic(damaged: bool) -> list[Block]:
    """300 records, each with one payload row and no entry: rows 1 to 40 of
    1 MiB, the rest of 100 bytes, so that the first metadata page holds 256
    and the eligible rows of a page pass 16 MiB. ``damaged``: row 8 one byte
    over the bound and row 17 with a 31-byte digest, between eligible
    rows."""
    records: list[Step] = []
    rows: list[Step] = []
    oversized: list[Step] = []
    short: list[Step] = []
    for index in range(1, 301):
        evidence_id = f"{0x71000000 + index:08x}-0000-4000-8000-000000000000"
        payload = bytes([index % 256]) * (_MIB if index <= 40 else 100)
        records.append(_record(evidence_id, payload))
        if damaged and index == 8:
            oversized.append(_copy(evidence_id, payload + b"x"))
        elif damaged and index == 17:
            short.append(_copy(evidence_id, payload, _sha(payload)[:31]))
        else:
            rows.append(_copy(evidence_id, payload))
    # Written in key order: the identity follows the insert order.
    before_8, after_8 = rows[:7], rows[7:]
    if not damaged:
        return [_ordinary(*records, *rows)]
    before_17, after_17 = after_8[:8], after_8[8:]
    return [
        _ordinary(*records, *before_8),
        _unchecked(_ATTIC_PAYLOAD, *oversized),
        _ordinary(*before_17),
        _unchecked(_ATTIC_DIGEST, *short),
        _ordinary(*after_17),
    ]


@pytest.mark.parametrize("damaged", [False, True], ids=["intact", "damaged"])
def test_attic_ranges_cross_both_boundaries_and_never_fetch_a_skipped_row(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    damaged: bool,
) -> None:
    """Two metadata pages of 256 and 44 rows; ranges within 16 MiB, ending
    at each row that is not eligible and resuming after it. The bounds the
    store sent, and the keys each range returned, never include the
    oversized row or the short-digest row: the pass judges them from their
    metadata, completes, and reports the damage."""
    config = custody(f"custody-crossing-attic-{damaged}")
    _apply(catalogue, config, _crossing_attic(damaged))
    ids = _keys(catalogue, config, "SELECT id FROM attic_payloads ORDER BY id")
    assert len(ids) == 300
    ranges = _Ranges(catalogue_scan.Sent(), "attic_payloads")
    _spied(monkeypatch, ranges)
    with catalogue_scan.recording(config.paths.data) as sent:
        ranges.sent = sent
        if damaged:
            assert _finding(catalogue, config).code == "custody_payload_invalid"
        else:
            _verified(catalogue, config)

    def at(position: int) -> int:
        return int(ids[position - 1])

    skipped: set[int] = set()
    if damaged:
        skipped = {at(8), at(17)}
        # [1..7], [9..16], [18..33] (16 MiB), [34..256], [257..300].
        expected = [
            (None, at(7)),
            (at(8), at(16)),
            (at(17), at(33)),
            (at(33), at(256)),
            (at(256), at(300)),
        ]
    else:
        # [1..16], [17..32] (16 MiB each), [33..256], [257..300].
        expected = [
            (None, at(16)),
            (at(16), at(32)),
            (at(32), at(256)),
            (at(256), at(300)),
        ]
    assert ranges.bounds() == expected
    assert ranges.pages() == 3
    fetched = [key for keys in ranges.fetched for key in keys]
    assert fetched == [key for key in ids if key not in skipped]
    # The sent bounds are ``expected``: none of them spans a skipped row.
    for after, last in expected:
        assert not any(
            (after is None or after < key) and key <= last for key in skipped
        )


def _crossing_outbox(oversized_at: int | None) -> list[Block]:
    """300 more exact records, each with one outbox entry and no row:
    entries 1 to 40 of 1 MiB, the rest of 100 bytes, each under the
    fixture's own audited mutation. ``oversized_at``: that entry one byte
    over the bound, on the second page, between eligible entries."""
    mutation = _INTACT_EVIDENCE_OUTBOX["mutation_id"]
    records: list[Step] = []
    entries: list[Step] = []
    oversized: list[Step] = []
    for index in range(1, 301):
        evidence_id = f"{0x72000000 + index:08x}-0000-4000-8000-000000000000"
        payload = bytes([index % 256]) * (_MIB if index <= 40 else 100)
        records.append(_record(evidence_id, payload))
        entry = _entry(
            work_id=f"{0x73000000 + index:08x}-0000-4000-8000-000000000000",
            evidence_id=evidence_id,
            payload=b"x" * (_MIB + 1) if index == oversized_at else payload,
            mutation_id=mutation,
        )
        (oversized if index == oversized_at else entries).append(entry)
    blocks = [_ordinary(*records, *entries)]
    if oversized:
        blocks.append(_unchecked(_OUTBOX_PAYLOAD, *oversized))
    return blocks


@pytest.mark.parametrize("oversized_at", [None, 270], ids=["intact", "oversized"])
def test_outbox_ranges_cross_both_boundaries_and_never_fetch_an_oversized_entry(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    oversized_at: int | None,
) -> None:
    """The fixture's one entry sorts first, then the 300. The walk keeps
    the row order and the first failure: an oversized
    entry is ``custody_outbox_invalid`` from its metadata, and no range
    the store sent, before or at it, holds it."""
    config = custody(f"custody-crossing-outbox-{oversized_at}")
    _apply(catalogue, config, _crossing_outbox(oversized_at))
    keys = _keys(
        catalogue, config, "SELECT work_id FROM evidence_outbox ORDER BY work_id"
    )
    assert len(keys) == 301
    ranges = _Ranges(catalogue_scan.Sent(), "evidence_outbox")
    _spied(monkeypatch, ranges)
    with catalogue_scan.recording(config.paths.data) as sent:
        ranges.sent = sent
        if oversized_at is None:
            assert _verified(catalogue, config).evidence_outbox_depth == 301
        else:
            assert _finding(catalogue, config).code == "custody_outbox_invalid"

    def at(position: int) -> str:
        return str(keys[position - 1])

    # Position 1 is the fixture's entry, of 13 bytes; the 300 follow it.
    if oversized_at is None:
        # [1..16], [17..32], [33..256] (the fixture's 13 bytes and 15 MiB,
        # then 16 MiB, then 9 MiB and the small), [257..301].
        expected = [
            (None, at(16)),
            (at(16), at(32)),
            (at(32), at(256)),
            (at(256), at(301)),
        ]
        assert ranges.pages() == 3
    else:
        skipped = at(oversized_at + 1)
        # Page 2 is walked to the oversized entry and no further.
        expected = [
            (None, at(16)),
            (at(16), at(32)),
            (at(32), at(256)),
            (at(256), at(oversized_at)),
        ]
        assert ranges.pages() == 2
        assert all(skipped not in keys_ for keys_ in ranges.fetched)
        for after, last in ranges.bounds():
            assert not (
                (after is None or str(after) < skipped) and skipped <= str(last)
            )
    assert ranges.bounds() == expected


def _unexpected_on_a_later_page() -> list[Block]:
    """300 records, each with one payload row of 100 bytes, and no entry:
    row 5's bytes are other bytes of the same length, stored with their
    own digest, so that only its fetched hash finds it; and, on the second
    page, the fixture's external-custody record gets a row of its own, at
    position 280."""
    records: list[Step] = []
    rows: list[Step] = []
    for index in range(1, 300):
        evidence_id = f"{0x74000000 + index:08x}-0000-4000-8000-000000000000"
        payload = bytes([index % 256]) * 100
        records.append(_record(evidence_id, payload))
        stored = bytes([(index + 1) % 256]) * 100 if index == 5 else payload
        rows.append(_copy(evidence_id, stored))
    rows.insert(279, _copy(_EXTERNAL_EVIDENCE_ID))
    return [_ordinary(*records, *rows)]


def test_a_hash_mismatch_early_does_not_end_the_pass_before_a_later_page(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Damage found by hashing a fetched row on the first page, an
    external-custody row on the second: the pass reads every later range
    and page, and the unexpected row's code wins."""
    config = custody("custody-mismatch-then-unexpected")
    _apply(catalogue, config, _unexpected_on_a_later_page())
    ids = _keys(catalogue, config, "SELECT id FROM attic_payloads ORDER BY id")
    assert len(ids) == 300
    ranges = _Ranges(catalogue_scan.Sent(), "attic_payloads")
    _spied(monkeypatch, ranges)
    with catalogue_scan.recording(config.paths.data) as sent:
        ranges.sent = sent
        assert _finding(catalogue, config).code == "custody_payload_unexpected"

    def at(position: int) -> int:
        return int(ids[position - 1])

    # Page 1 is one range; page 2 splits at the unexpected row.
    assert ranges.bounds() == [
        (None, at(256)),
        (at(256), at(279)),
        (at(280), at(300)),
    ]
    assert ranges.pages() == 3
    assert [key for keys in ranges.fetched for key in keys] == [
        key for key in ids if key != at(280)
    ]


class _Tracked(bytearray):
    """A payload value the test can hold a weak reference to: bytes take
    none. ``hashlib`` and ``len`` read it as they read bytes."""


class _Reclaimed:
    """The store connection of the custody phase, wrapped: each range read's
    payload (and digest) values are replaced by ``_Tracked`` copies held
    only weakly here, and at the start of every statement each one handed
    out before is checked to be gone. ``late`` lists what was still alive,
    by the statement it was alive at; ``checked`` counts the statements
    that followed some range, so that the check cannot pass for want of
    one."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._handed: list[weakref.ref[_Tracked]] = []
        self.late: list[str] = []
        self.checked = 0
        self.ranges = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def execute(self, sql_text: str, parameters: Any = (), /) -> Any:
        if self._handed:
            self.checked += 1
            alive = sum(1 for ref in self._handed if ref() is not None)
            if alive:
                self.late.append(f"{alive} alive at {sql_text[:48]!r}")
        result = self._inner.execute(sql_text, parameters)
        ranged = sql_text.startswith(
            ("SELECT work_id, payload FROM", "SELECT id, payload, digest FROM")
        )
        return _TrackedResult(self, result) if ranged else result


class _TrackedResult:
    def __init__(self, owner: _Reclaimed, inner: Any) -> None:
        self._owner = owner
        self._inner = inner

    def fetchall(self) -> list[Any]:
        rows = []
        for row in self._inner.fetchall():
            values = [row[0]]
            for value in row[1:]:
                tracked = _Tracked(value)
                self._owner._handed.append(weakref.ref(tracked))
                values.append(tracked)
            rows.append(tuple(values))
        self._owner.ranges += 1
        return rows


def _megabyte_copies(count: int, *, queued: bool) -> list[Block]:
    """``count`` more exact records of 1 MiB each, each with one outbox
    entry (``queued``) or one payload row: two ranges or more."""
    mutation = _INTACT_EVIDENCE_OUTBOX["mutation_id"]
    records: list[Step] = []
    copies: list[Step] = []
    for index in range(1, count + 1):
        evidence_id = f"{0x75000000 + index:08x}-0000-4000-8000-000000000000"
        payload = bytes([index % 256]) * _MIB
        records.append(_record(evidence_id, payload))
        copies.append(
            _entry(
                work_id=f"{0x76000000 + index:08x}-0000-4000-8000-000000000000",
                evidence_id=evidence_id,
                payload=payload,
                mutation_id=mutation,
            )
            if queued
            else _copy(evidence_id, payload)
        )
    return [_ordinary(*records, *copies)]


@pytest.mark.parametrize("queued", [True, False], ids=["outbox", "attic"])
def test_no_payload_outlives_its_range_into_the_next_statement(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    queued: bool,
) -> None:
    """Seventeen copies of 1 MiB make two ranges on one page: at the start
    of the second range's statement, of the next metadata page's and of
    every later one, no payload or digest value of an earlier range is
    alive."""
    config = custody(f"custody-reclaimed-{queued}")
    _apply(catalogue, config, _megabyte_copies(17, queued=queued))
    wrapped: list[_Reclaimed] = []
    original = verification._verify_custody

    def custody_phase(connection: Any, events: Any, *rest: Any) -> Any:
        wrapped.append(_Reclaimed(connection))
        return original(wrapped[-1], events, *rest)

    monkeypatch.setattr(verification, "_verify_custody", custody_phase)
    _verified(catalogue, config)
    (tracker,) = wrapped
    # The scan under test read two ranges (the fixture's 13-byte entry
    # beside fifteen copies, then two; or the Attic's sixteen, then one,
    # after the outbox's one range): the next range, the next page and the
    # checks after them were each checked.
    assert tracker.ranges == (2 if queued else 3)
    assert tracker.checked >= 3
    assert tracker.late == []


def test_an_oversized_payload_row_is_judged_unfetched(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = custody("custody-oversized-row")
    _apply(
        catalogue,
        config,
        [
            _ordinary(_UNQUEUE),
            _unchecked(_ATTIC_PAYLOAD, _copy(payload=b"x" * (_MIB + 1))),
        ],
    )
    ranges = _Ranges(catalogue_scan.Sent(), "attic_payloads")
    _spied(monkeypatch, ranges)
    with catalogue_scan.recording(config.paths.data) as sent:
        ranges.sent = sent
        assert _finding(catalogue, config).code == "custody_payload_invalid"
    assert ranges.pages() == 2
    assert (ranges.bounds(), ranges.fetched) == ([], [])


def test_an_oversized_outbox_entry_is_judged_unfetched(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = custody("custody-oversized-entry")
    _apply(
        catalogue,
        config,
        [
            _ordinary(_UNQUEUE),
            _unchecked(_OUTBOX_PAYLOAD, _entry(payload=b"x" * (_MIB + 1))),
        ],
    )
    ranges = _Ranges(catalogue_scan.Sent(), "evidence_outbox")
    _spied(monkeypatch, ranges)
    with catalogue_scan.recording(config.paths.data) as sent:
        ranges.sent = sent
        assert _finding(catalogue, config).code == "custody_outbox_invalid"
    assert ranges.pages() == 1
    assert (ranges.bounds(), ranges.fetched) == ([], [])


# --- The first key ---------------------------------------------------------------


@pytest.mark.parametrize("identity", [0, -1])
def test_a_payload_row_at_an_identity_of_zero_or_below_is_read(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig], identity: int
) -> None:
    """The first page has no lower bound: a row whose identity an import or
    a tamper set at 0 or below is read like any other, here a damaged one
    that is the record's only copy."""
    config = custody(f"custody-identity-{identity}")
    _apply(
        catalogue,
        config,
        [
            _ordinary(
                _UNQUEUE,
                (
                    "INSERT INTO attic_payloads (id, evidence_id, payload, digest) "
                    "OVERRIDING SYSTEM VALUE VALUES (?, ?, ?, ?)",
                    (identity, str(_EXACT_EVIDENCE_ID), _OTHER, _sha(_OTHER)),
                ),
            )
        ],
    )
    assert _keys(catalogue, config, "SELECT id FROM attic_payloads") == [identity]
    assert _finding(catalogue, config).code == "custody_payload_invalid"


def test_an_empty_work_id_sorts_first_and_is_read(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig]
) -> None:
    """With its CHECK lifted, an entry whose ``work_id`` is empty sorts
    before every other; the first page has no lower bound, so the outbox
    phase reads it and refuses its identity. A first page after ``''``
    would have skipped it and reported the duplicate it also makes."""
    config = custody("custody-empty-work-id")
    _apply(catalogue, config, [_unchecked(_OUTBOX_WORK_ID, _entry(work_id=""))])
    assert (
        _keys(
            catalogue, config, "SELECT work_id FROM evidence_outbox ORDER BY work_id"
        )[0]
        == ""
    )
    assert _finding(catalogue, config).code == "custody_value_invalid"


# --- The pure parts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("after", "rows", "expected"),
    [
        pytest.param(None, [], [], id="empty"),
        pytest.param(
            None,
            [(1, 10, True), (2, 10, True)],
            [(None, 2, (1, 2))],
            id="one-range-from-the-first-key",
        ),
        pytest.param(
            5,
            [(6, 10, True), (7, 10, False), (8, 10, True)],
            [(5, 6, (6,)), (7, 8, (8,))],
            id="split-at-a-skipped-key",
        ),
        pytest.param(
            None,
            [(1, 10, False), (2, 10, True)],
            [(1, 2, (2,))],
            id="a-skipped-first-key-bounds-the-next",
        ),
        pytest.param(
            None,
            [(1, 10, False), (2, 10, False)],
            [],
            id="nothing-eligible",
        ),
        pytest.param(
            None,
            [(1, 16 * _MIB - 1, True), (2, 1, True), (3, 1, True)],
            [(None, 2, (1, 2)), (2, 3, (3,))],
            id="the-budget-is-inclusive",
        ),
    ],
)
def test_ranges_are_contiguous_eligible_keys_within_the_budget(
    after: object,
    rows: list[tuple[object, int, bool]],
    expected: list[tuple[object, object, tuple[object, ...]]],
) -> None:
    assert [
        (span.after, span.last, span.keys) for span in verification._spans(after, rows)
    ] == expected


def test_a_range_that_returns_other_keys_is_not_matched() -> None:
    span = verification._Span(1, 3, (2, 3))
    assert verification._matched([(2, b"a"), (3, b"b")], span) == {
        2: (b"a",),
        3: (b"b",),
    }
    for rows in (
        [(2, b"a")],
        [(2, b"a"), (3, b"b"), (4, b"c")],
        [(3, b"b"), (2, b"a")],
    ):
        with pytest.raises(verification._RangeDiffers):
            verification._matched(rows, span)
    with pytest.raises(VerificationError) as caught:
        verification._matched([(2, b"a"), (2, b"a"), (3, b"b")], span)
    assert not isinstance(caught.value, verification._RangeDiffers)
    assert caught.value.code == "custody_value_invalid"


class _Failing:
    """A connection whose every statement fails with ``sqlstate``."""

    def __init__(self, sqlstate: str | None) -> None:
        self.sqlstate = sqlstate

    def execute(self, *arguments: object) -> Any:
        error = StoreError(f"{self.sqlstate} store_statement_failed")
        vars(error)["sqlstate"] = self.sqlstate
        raise error


_DESCRIPTOR_FIRST_PAGE = (
    "SELECT d.fact_id, octet_length(d.descriptor), "
    "d.recorded_at = f.recorded_at, f.assertion_id IS NOT NULL "
    "FROM fact_descriptors d "
    "JOIN facts f ON f.fact_id = d.fact_id ORDER BY d.fact_id LIMIT ?"
)
_DESCRIPTOR_FIRST_RANGE = (
    "SELECT k.fact_id, d.descriptor FROM fact_descriptors k "
    "LEFT JOIN fact_descriptors d ON d.fact_id = k.fact_id "
    "AND CAST(octet_length(d.descriptor) AS bigint) <= ? "
    "WHERE k.fact_id <= ? ORDER BY k.fact_id"
)


class _PageThenFailing:
    """A connection whose first statement, the descriptors' first metadata
    page, returns one legal row and whose second, that row's payload range,
    fails as ``_Failing`` does. Any other statement fails the test."""

    _FACT = "00000001-0000-4000-8000-000000000000"

    def __init__(self, failing: _Failing) -> None:
        self.failing = failing
        self.expected = [
            (_DESCRIPTOR_FIRST_PAGE, (verification._PAGE_ROWS,)),
            (_DESCRIPTOR_FIRST_RANGE, (MAX_DESCRIPTOR_BYTES, self._FACT)),
        ]

    def execute(self, *arguments: object) -> Any:
        assert self.expected, f"an unexpected statement: {arguments!r}"
        assert arguments == self.expected.pop(0)
        if self.expected:
            rows = [(self._FACT, 20, True, True)]
            return type("Rows", (), {"fetchall": lambda _: rows})()
        return self.failing.execute(*arguments)


def _descriptor_payloads(connection: Any) -> object:
    page = _PageThenFailing(connection)
    facts = {page._FACT: verification._StoredFact("realm", "t", "ingest", "p", "a")}
    verification._verify_descriptors(cast(Any, page), facts, {page._FACT: "0" * 64})
    return None


_CUSTODY_READS: dict[str, Callable[[Any], object]] = {
    # Recall v2's descriptor reads: the metadata page, the payload range
    # after a legal page, and the derived table.
    "descriptor-page": lambda c: verification._verify_descriptors(c, {}, {}),
    "descriptor-payload": _descriptor_payloads,
    "derived": lambda c: verification._verify_derived_descriptors(c, {}, {}),
    "outbox": lambda c: verification._paged_evidence_outbox(c, {}, set()),
    "attic": lambda c: verification._verify_attic_payloads(c, {}),
    "unique": verification._verify_outbox_unique,
    "copies": verification._verify_copies_agree,
    "held": verification._verify_custody_held,
    "text": lambda c: verification._unreadable_texts(c, True),
}


@pytest.mark.parametrize("read", sorted(_CUSTODY_READS))
@pytest.mark.parametrize(
    ("sqlstate", "code"),
    [
        ("57014", "catalogue_unavailable"),
        ("55P03", "catalogue_unavailable"),
        ("XX000", "custody_value_invalid"),
        (None, "custody_value_invalid"),
    ],
)
def test_every_custody_read_maps_a_timeout_first(
    read: str, sqlstate: str | None, code: str
) -> None:
    """Each custody read, as the store would fail it: a
    statement or lock timeout is ``catalogue_unavailable``, any other
    failure the phase's finding, as before."""
    with pytest.raises(VerificationError) as caught:
        _CUSTODY_READS[read](_Failing(sqlstate))
    assert caught.value.code == code
    assert getattr(caught.value.__cause__, "sqlstate", None) == sqlstate


# --- The descriptors' ranges ----------------------------------------------------------


@pytest.mark.parametrize("damaged", [False, True])
def test_a_descriptor_range_between_two_keys_is_read_and_judged(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    damaged: bool,
) -> None:
    """With a budget of one row, each descriptor after the first is a range
    from the key before it, within a page and across two."""
    monkeypatch.setattr(verification, "_RANGE_BYTES", 1)
    monkeypatch.setattr(verification, "_PAGE_ROWS", 2)
    config = custody("descriptor-ranges")
    ingested = _custody_authority(
        catalogue.store(config.paths.data.name), 0x60000000, NOW + timedelta(seconds=5)
    ).ingest(
        Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID),
        IngestAssertion(
            scope=_CUSTODY_SCOPE,
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=tuple(
                FactDraft(body=f"account {n}", valid_from=None, valid_to=None)
                for n in range(3)
            ),
            requested_trust=TrustClass.CANDIDATE,
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
        descriptors=tuple(Descriptors(f"subject {n}", (), ()) for n in range(3)),
    )
    assert isinstance(ingested, Committed)
    first, second, third = sorted(str(fact) for fact in ingested.value.fact_ids)
    if damaged:
        _tamper(
            catalogue,
            config,
            "data",
            (
                (
                    "UPDATE fact_descriptors SET descriptor = ? WHERE fact_id = ?",
                    (b'{"subject":"another"}', third),
                ),
            ),
        )
    read: list[tuple[object, object]] = []
    original = verification._descriptor_range

    def recording(connection: Any, span: verification._Span) -> dict[object, Any]:
        read.append((span.after, span.last))
        return original(connection, span)

    monkeypatch.setattr(verification, "_descriptor_range", recording)
    if damaged:
        assert _finding(catalogue, config).code == "custody_reference_invalid"
    else:
        assert _verified(catalogue, config).fact_count == 5
    assert read == [(None, first), (first, second), (second, third)]


def test_a_rebuild_never_fetches_a_descriptor_inserted_after_its_lengths_were_read(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session outside Cairn commits an oversized descriptor of an
    existing fact between the metadata page and the payload range that
    covers its key. The range names the row and not its bytes, and the
    rebuild refuses the change; the next verification refuses the row by
    its length."""
    config = custody("descriptor-late")
    name = config.paths.data.name
    ingested = _custody_authority(
        catalogue.store(name), 0x60000000, NOW + timedelta(seconds=5)
    ).ingest(
        Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID),
        IngestAssertion(
            scope=_CUSTODY_SCOPE,
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=(FactDraft(body="account", valid_from=None, valid_to=None),),
            requested_trust=TrustClass.CANDIDATE,
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
        descriptors=(Descriptors("subject", (), ()),),
    )
    assert isinstance(ingested, Committed)
    (described,) = ingested.value.fact_ids
    assert str(_SOURCE_FACT_ID) < str(described)
    oversized = b"x" * (MAX_DESCRIPTOR_BYTES + 1)
    fetched: list[list[tuple[str, bool]]] = []
    read_range, matched = verification._descriptor_range, verification._matched

    def judged(rows: list[Any], span: verification._Span) -> dict[object, Any]:
        fetched.append([(row[0], row[1] is None) for row in rows])
        return matched(rows, span)

    def late(connection: Any, span: verification._Span) -> dict[object, Any]:
        _tamper(
            catalogue,
            config,
            "ordinary",
            (
                _row(
                    "fact_descriptors",
                    {
                        "fact_id": str(_SOURCE_FACT_ID),
                        "descriptor": oversized,
                        "recorded_at": canonical_timestamp(NOW),
                    },
                ),
            ),
        )
        with monkeypatch.context() as patch:
            patch.setattr(verification, "_matched", judged)
            return read_range(connection, span)

    with monkeypatch.context() as patch:
        patch.setattr(verification, "_descriptor_range", late)
        with pytest.raises(VerificationError) as caught:
            catalogue.rebuild_scope_index(name, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"
    assert fetched == [[(str(_SOURCE_FACT_ID), True), (str(described), False)]]
    assert _finding(catalogue, config).code == "custody_value_invalid"


# --- Undecodable bodies and invalidation reasons ------------------------------------

# Every boundary of well-formed UTF-8: each lead byte with the first and last
# continuation it takes and the ones just outside, cut short and overlong.
_OCTETS = sorted(
    {bytes((lead,)) for lead in range(256)}
    | {
        bytes((lead, *(tail)))[:length]
        for lead in range(0xC0, 0x100)
        for second in (0x00, 0x7F, 0x80, 0x8F, 0x90, 0x9F, 0xA0, 0xBF, 0xC0, 0xFF)
        for last in (0x7F, 0x80, 0xBF, 0xC0)
        for tail in ((second, last, last), (second, 0x80, last))
        for length in (2, 3, 4)
    }
    | {
        b"a\x00b",
        b"\n",
        "caf\u00e9 \u672c \U0001f600".encode() * 50,
        b"ok" * 9 + b"\xc3",
    }
)


def _decodes(value: bytes) -> bool:
    try:
        value.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def test_the_server_judges_utf8_as_the_reader_does(
    postgres_database: PostgresDatabase,
) -> None:
    with pg_connect(postgres_database.conninfo()) as connection:
        rows = connection.execute(
            "SELECT v, encode(v, 'hex') ~ %s FROM unnest(%s::bytea[]) v",
            (UTF8_HEX, _OCTETS),
        ).fetchall()
    assert len(rows) == len(_OCTETS)
    assert [value for value, valid in rows if valid != _decodes(value)] == []
    assert {valid for _, valid in rows} == {True, False}


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        ("UPDATE facts SET body = ? WHERE assertion_id IS NOT NULL", "body"),
        ("UPDATE facts SET body = ? WHERE promoted_by IS NOT NULL", "body"),
        ("UPDATE fact_invalidations SET reason = ?", "reason"),
    ],
    ids=["ingested-body", "promoted-body", "reason"],
)
@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (b"\xff", False),
        (b"cut short \xe6\x9c", False),
        (b"a\x00b", True),
        ("caf\u00e9 \u672c".encode(), True),
    ],
    ids=["no-lead-byte", "truncated", "nul", "non-ascii"],
)
def test_an_undecodable_body_or_reason_is_refused(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    statement: str,
    constraint: str,
    value: bytes,
    valid: bool,
) -> None:
    """On a later page as on the first, and U+0000 is text like any other."""
    monkeypatch.setattr(verification, "_PAGE_ROWS", 1)
    config = custody(f"undecodable-{constraint}")
    _tamper(catalogue, config, "data", ((statement, (value,)),))
    # A changed text that can be read is no unreadable text, only another one.
    assert _finding(catalogue, config).code == (
        "custody_binding_mismatch" if valid else "stored_text_unreadable"
    )


# --- Timeouts at a named custody statement (build condition 1) -----------------------

_ATTIC_FIRST_PAGE = (
    "SELECT id, evidence_id, octet_length(payload), octet_length(digest) "
    "FROM attic_payloads ORDER BY id LIMIT ?"
)
_OUTBOX_FIRST_PAGE = (
    "SELECT work_id, kind, evidence_id, mutation_id, octet_length(payload), "
    "created_at, attempts, last_attempt_at FROM evidence_outbox "
    "ORDER BY work_id LIMIT ?"
)
_AUDIT_FIRST_PAGE = (
    "SELECT chain_kind, chain_identity, sequence, event_id, recorded_at, "
    "previous_hash, event_hash, action_kind, action_code, outcome, "
    "reason_code, canonical_event FROM audit_events "
    "ORDER BY chain_kind, chain_identity, sequence LIMIT ?"
)
_SESSIONS_FIRST_PAGE = (
    "SELECT * FROM memory_sessions WHERE mutation_id > ? ORDER BY mutation_id LIMIT ?"
)
# Which of the two timeouts ends the blocked statement first, by the store's
# own bounds: the other is a minute.
_TIMEOUTS = {
    "55P03": {"statement_timeout_ms": 60_000, "lock_timeout_ms": 300},
    "57014": {"statement_timeout_ms": 1_500, "lock_timeout_ms": 60_000},
}


@pytest.mark.parametrize("sqlstate", sorted(_TIMEOUTS))
@pytest.mark.parametrize(
    ("statement", "table"),
    [
        (_ATTIC_FIRST_PAGE, "attic_payloads"),
        (_OUTBOX_FIRST_PAGE, "evidence_outbox"),
        (_AUDIT_FIRST_PAGE, "audit_events"),
        (_SESSIONS_FIRST_PAGE, "memory_sessions"),
    ],
    ids=["attic", "outbox", "audit", "sessions"],
)
def test_a_timeout_at_a_custody_statement_is_catalogue_unavailable(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    sqlstate: str,
    statement: str,
    table: str,
) -> None:
    """The lock is taken after the engine phase, immediately before the
    named statement is sent, on a table the run has not read yet: the
    statement is the one that fails, with the SQLSTATE its store's
    shortened timeout gives, and that SQLSTATE is what the mapping
    received. The production timeouts are not changed."""
    config = custody(f"custody-timeout-{table}-{sqlstate}")
    name = config.paths.data.name
    store = catalogue.timed(name, **_TIMEOUTS[sqlstate])
    with catalogue_scan.blocked_at(config.paths.data, statement, table) as fault:
        with pytest.raises(VerificationError) as caught:
            verify_store(store, INSTANCE_ID)
    assert fault.trace[fault.index or 0][0] == to_numbered(statement)[0]
    assert [(status, state) for status, state, _ in fault.evidence] == [
        ("FATAL_ERROR", sqlstate)
    ]
    assert caught.value.code == "catalogue_unavailable"
    assert getattr(caught.value.__cause__, "sqlstate", None) == sqlstate
    # Nothing was found: the same catalogue verifies once the lock is gone.
    assert verify_store(store, INSTANCE_ID).evidence_outbox_depth == 1


def test_a_rebuild_that_times_out_at_a_custody_statement_is_unavailable(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig]
) -> None:
    """The rebuild runs the same custody checks in its write transaction
    (decision 8), where the store raises the timeout as contention; the
    rebuild maps that to ``catalogue_unavailable`` and commits nothing."""
    config = custody("custody-timeout-rebuild")
    with catalogue_scan.blocked_at(
        config.paths.data, _ATTIC_FIRST_PAGE, "attic_payloads"
    ) as fault:
        with pytest.raises(VerificationError) as caught:
            catalogue.rebuild_scope_index(config.paths.data.name, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"
    assert fault.index is not None


def test_an_unreadable_body_does_not_stop_the_scope_index_rebuild(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig]
) -> None:
    """The rebuild is the only repair of ``scope_index_invalid``."""
    config = custody("undecodable-rebuild")
    _tamper(
        catalogue,
        config,
        "data",
        (
            ("DELETE FROM audit_scope_index", ()),
            ("UPDATE facts SET body = ?", (b"\xff",)),
        ),
    )
    assert _finding(catalogue, config).code == "scope_index_invalid"
    catalogue.rebuild_scope_index(config.paths.data.name, INSTANCE_ID)
    assert _finding(catalogue, config).code == "stored_text_unreadable"


def test_cairn_verify_names_a_bounded_list_of_unreadable_facts(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(verification, "UNREADABLE_NAMED", 1)
    config = custody("undecodable-named")
    _tamper(
        catalogue,
        config,
        "data",
        (
            ("UPDATE facts SET body = ?", (b"\xff",)),
            ("UPDATE fact_invalidations SET reason = ?", (b"\xff",)),
        ),
    )
    found = {
        "bodies": 2,
        "reasons": 1,
        "facts": 2,
        "fact_ids": [min(str(_SOURCE_FACT_ID), str(_PROMOTED_FACT_ID))],
    }
    name = config.paths.data.name
    status, printed = _cli_verify(catalogue, name, monkeypatch, capsys)
    assert status == 4
    assert printed == {
        "status": "error",
        "code": "stored_text_unreadable",
        "unreadable_texts": found,
    }
    status, printed = _cli_verify(
        catalogue, name, monkeypatch, capsys, "--accept-unreadable-texts"
    )
    assert (status, printed["status"]) == (0, "ok")
    assert printed["unreadable_texts"] == found


def test_a_rebuild_inherits_the_custody_checks(
    catalogue: Catalogue, custody: Callable[[str], CairnConfig]
) -> None:
    config = custody("custody-rebuild-damaged")
    _apply(catalogue, config, [_ordinary(_UNQUEUE, _copy(payload=_OTHER))])
    with pytest.raises(VerificationError) as caught:
        catalogue.rebuild_scope_index(config.paths.data.name, INSTANCE_ID)
    assert caught.value.code == "custody_payload_invalid"


# --- Through the CLI and the start (decisions 6 and 7) -------------------------------


def _cli_verify(
    catalogue: Catalogue,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *options: str,
) -> tuple[int, dict[str, Any]]:
    """``cairn verify`` on the catalogue by its ``store:`` configuration,
    the fixture's store handed over first and after: its status and the
    last line it printed, on stdout for exit 0, else on stderr."""
    config = served.configured(catalogue, name, INSTANCE_ID)
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))
    catalogue.hand_over(name)
    try:
        status = cli.main(["verify", "--config", "unused.yaml", *options])
    finally:
        catalogue.hand_over(name)
    printed = capsys.readouterr()
    return status, json.loads((printed.err, printed.out)[status == 0].splitlines()[-1])


def _start(
    catalogue: Catalogue, name: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[VerificationError, list[dict[str, Any]], Any]:
    """A server's start on the catalogue, through the lifespan: what it
    raised, its log lines and the refusal it left for ``serve``."""
    config = served.configured(catalogue, name, INSTANCE_ID)
    log = StringIO()
    logger = configure_logging(log)
    monkeypatch.setattr(composition, "configure_logging", lambda stream: logger)
    application = composition.build_application(config)

    async def run() -> None:
        # The start may wait out the store's own timeouts.
        async with LifespanManager(application, startup_timeout=60):
            pass

    catalogue.hand_over(name)
    try:
        with pytest.raises(VerificationError) as caught:
            asyncio.run(run())
    finally:
        catalogue.hand_over(name)
    events = [json.loads(line) for line in log.getvalue().splitlines()]
    return caught.value, events, application.state.start_refusal


def _search_runs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The stores the Attic's search check ran on (PR 5.5c), the check
    itself run as it is."""
    runs: list[object] = []
    real = verification._verify_attic_search

    def counted(target: Any) -> Any:
        runs.append(target)
        return real(target)

    monkeypatch.setattr(verification, "_verify_attic_search", counted)
    return runs


def test_a_custody_finding_is_exit_4_and_refuses_the_start(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Neither ``cairn verify`` nor the start runs the search check after
    the custody finding (PR 5.5c)."""
    config = custody("custody-finding-surfaces")
    name = config.paths.data.name
    _apply(catalogue, config, [_ordinary(_UNQUEUE, _copy(payload=_OTHER))])
    runs = _search_runs(monkeypatch)
    assert _cli_verify(catalogue, name, monkeypatch, capsys) == (
        4,
        {"status": "error", "code": "custody_payload_invalid"},
    )
    raised, events, refusal = _start(catalogue, name, monkeypatch)
    assert runs == []
    assert raised.code == "custody_payload_invalid"
    (failed,) = [line for line in events if line["event"] == "runtime_start_failed"]
    assert (failed["failure_code"], failed["dependency"]) == (
        "catalogue_invalid",
        "catalogue",
    )
    assert refusal == composition.StartRefusal("custody_payload_invalid", None)
    assert [line for line in events if line["event"] == "runtime_started"] == []


def test_a_custody_timeout_is_exit_3_and_data_unavailable_at_the_start(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the product's own timeouts: the blocked first Attic page ends
    by one of them, in the CLI's store and in the server's."""
    config = custody("custody-timeout-surfaces")
    name = config.paths.data.name
    path = config.paths.data
    with catalogue_scan.blocked_at(path, _ATTIC_FIRST_PAGE, "attic_payloads") as fault:
        status, printed = _cli_verify(catalogue, name, monkeypatch, capsys)
    assert fault.index is not None
    assert (status, printed) == (
        3,
        {"status": "error", "code": "catalogue_unavailable"},
    )
    with catalogue_scan.blocked_at(path, _ATTIC_FIRST_PAGE, "attic_payloads") as fault:
        raised, events, refusal = _start(catalogue, name, monkeypatch)
    assert fault.index is not None
    assert raised.code == "catalogue_unavailable"
    (failed,) = [line for line in events if line["event"] == "runtime_start_failed"]
    assert (failed["failure_code"], failed["dependency"]) == (
        "data_unavailable",
        "catalogue",
    )
    assert refusal == composition.StartRefusal("catalogue_unavailable", None)


# --- The Attic's search check, cairn verify only (slice 5, PR 5.5c) -----------------
#
# Each outcome is reported beside custody's inventory, exit 0; a custody
# finding stays exit 4 with its code alone and the check does not run
# (test_a_custody_finding_is_exit_4_and_refuses_the_start, above). The row
# states themselves are tested in tests/evidence/test_pg_search_repair.py.


def _searched(outcome: str, **counts: int) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "searchable": 0,
        "unsearchable": 0,
        "missing": 0,
        "mismatched": 0,
        **counts,
    }


def test_cairn_verify_reports_the_search_check_apart_from_custody(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Delivered custody, then: no search row is drift (missing); the
    repair pass's row is consistent; its vector set NULL offline is drift
    (mismatched); a builder that cannot reach the store is an incomplete
    check. Each is exit 0 with status ok and custody's evidence count, and
    the line it prints does not contain the fixture payload whole. The
    search check's spy records four runs in all (the control for the
    tests in this file that assert it records none)."""
    config = custody("custody-search-check")
    name = config.paths.data.name
    _apply(catalogue, config, [_ordinary(_UNQUEUE, _copy())])
    runs = _search_runs(monkeypatch)

    def search() -> dict[str, Any]:
        status, printed = _cli_verify(catalogue, name, monkeypatch, capsys)
        assert (status, printed["status"], printed["evidence_count"]) == (0, "ok", 2)
        assert _PAYLOAD.decode() not in json.dumps(printed)
        return dict(printed["attic_search"])

    assert search() == _searched("search_drift", missing=1)
    transactions = CatalogueTransactions(
        catalogue.store(name),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: INSTANCE_ID,
    )
    assert PostgresAttic(transactions).repair_search(logger=None) == (1, 0)
    assert search() == _searched("search_consistent", searchable=1)
    conninfo = catalogue.database(name).conninfo()
    with pg_connect(conninfo, autocommit=True) as admin:
        admin.execute("UPDATE cairn_index.attic_search SET vector = NULL")
    assert search() == _searched("search_drift", mismatched=1)

    def unreachable(store: Any, text: str) -> bool:
        raise StoreError("store_no_connection")

    with monkeypatch.context() as patched:
        patched.setattr(pg_attic, "_vector_limited", unreachable)
        assert search() == _searched("search_check_incomplete")
    # The positive control for the spy: four runs in all, not one per case.
    assert len(runs) == 4


def _served_store(
    catalogue: Catalogue,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    check: Callable[[Any], None],
) -> None:
    """Start a server on the catalogue and, once it serves, ``check`` its store."""
    stores: list[Any] = []

    def observed(store: Any, *arguments: Any, **options: Any) -> Any:
        stores.append(store)
        return verify_store(store, *arguments, **options)

    monkeypatch.setattr(composition, "verify_store", observed)
    served_config = served.configured(catalogue, name, INSTANCE_ID, attic=True)
    application, _ = served.composed(
        catalogue, name, lambda: composition.build_application(served_config)
    )

    async def run() -> None:
        async with LifespanManager(application, startup_timeout=60):
            assert application.state.catalogue_state is not None
            check(stores[0])

    catalogue.hand_over(name)
    try:
        asyncio.run(run())
    finally:
        catalogue.hand_over(name)


def _grant_at_root(tx: Any) -> None:
    insert_grant(
        tx,
        uuid4(),
        _CUSTODY_AGENT_ID,
        scope_segments="[]",
        operations='["ingest","invalidate","promote","retrieve"]',
        read_clearance="restricted",
        write_classifications='["internal"]',
        created_at="2026-08-05T12:00:00.000000Z",
        expires_at="2027-08-05T12:00:00.000000Z",
    )


@pytest.fixture
def texts(catalogue: Catalogue) -> tuple[CairnConfig, dict[str, str]]:
    """A catalogue with every kind of text the stored-text check counts, and
    the fact each belongs to."""
    config = _copier(catalogue, "texts-source", _seed_custody_catalogue)("texts")
    store = catalogue.store("texts")
    with store.write() as tx:
        _grant_at_root(tx)
        tx.commit()
    actor = Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID)
    facts = write_every_text(store, actor, "local", NOW + timedelta(seconds=9))
    _verified(catalogue, config)
    return config, {name: str(fact) for name, fact in facts.items()}


_TEXT_READS = {
    "body": "SELECT f.body FROM facts f WHERE f.fact_id = ?",
    "reason": "SELECT superseded_by, principal_id, reason, invalidated_at "
    "FROM fact_invalidations WHERE fact_id = ?",
}


def _damaged(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    *names: str,
    value: bytes = b"\xff",
    also: tuple[Step, ...] = (),
) -> None:
    config, facts = texts
    steps = tuple((DAMAGE[STORED_TEXTS[n]], (value, facts[n])) for n in names)
    _tamper(catalogue, config, "data", (*steps, *also))


@pytest.mark.parametrize(
    "names", [*((name,) for name in STORED_TEXTS), tuple(STORED_TEXTS)], ids="+".join
)
def test_every_counted_text_is_served_refused_by_name_and_accepted(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    names: tuple[str, ...],
) -> None:
    """Whoever wrote the text, no other phase refuses it first."""
    config, facts = texts
    with pg_connect(catalogue.database("texts").conninfo()) as connection:
        for name in names:
            require_bound(connection, facts[name], STORED_TEXTS[name])
    _damaged(catalogue, texts, *names)
    columns = [STORED_TEXTS[name] for name in names]
    affected = sorted({facts[name] for name in names})
    found = verification.UnreadableTexts(
        columns.count("body"), columns.count("reason"), len(affected), tuple(affected)
    )
    refused = _finding(catalogue, config)
    assert isinstance(refused, verification.UnreadableTextError)
    assert refused.unreadable == found
    store = catalogue.store("texts")
    accepted = verify_store(store, INSTANCE_ID, stored_text="report")
    assert accepted.unreadable_texts == found

    def unreadable(store: Any) -> None:
        for name in names:
            with store.read() as connection:
                query = _TEXT_READS[STORED_TEXTS[name]]
                with pytest.raises(StoreError, match="store_value_unreadable"):
                    connection.execute(query, (facts[name],)).fetchone()

    _served_store(catalogue, "texts", monkeypatch, unreadable)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("session", "session_integrity_invalid"),
        ("proposal-source", "proposal_integrity_invalid"),
        ("proposal-publication", "proposal_integrity_invalid"),
        ("superseded", "idempotency_invalid"),
    ],
)
def test_a_text_that_decodes_but_does_not_match_is_refused(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    name: str,
    code: str,
) -> None:
    _damaged(catalogue, texts, name, value=b"another text")
    assert _finding(catalogue, texts[0]).code == code


_LATE = "2026-09-05T12:00:00.000000Z"


@pytest.mark.parametrize(
    ("statement", "values", "code"),
    [
        (
            "UPDATE facts SET assertion_id = (SELECT assertion_id FROM facts "
            "WHERE fact_id = ?) WHERE fact_id = ?",
            ("proposal-source", "ingested"),
            "custody_fact_unaccounted",
        ),
        (
            "UPDATE fact_invalidations SET invalidated_at = ? WHERE fact_id = ?",
            (_LATE, "withdrawn"),
            "custody_invalidation_unaccounted",
        ),
        (
            "DELETE FROM idempotency_records WHERE original_event_id = ("
            "SELECT event_id FROM audit_events WHERE action_code = 'invalidate' "
            "AND position(convert_to(?, 'UTF8') IN canonical_event) > 0)",
            ("withdrawn",),
            "custody_invalidation_unaccounted",
        ),
        (
            "UPDATE idempotency_records SET created_at = ? "
            "WHERE position(convert_to(?, 'UTF8') IN result_bytes) > 0",
            (_LATE, "withdrawn"),
            "idempotency_invalid",
        ),
    ],
    ids=["assertion", "invalidation-time", "invalidation-receipt", "result-time"],
)
def test_a_row_that_disagrees_with_its_event_or_receipt_is_refused(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    statement: str,
    values: tuple[str, ...],
    code: str,
) -> None:
    """Each changed row is well formed and still names its own principal."""
    config, facts = texts
    parameters = tuple(facts.get(value, value) for value in values)
    _tamper(catalogue, config, "data", ((statement, parameters),))
    assert _finding(catalogue, config).code == code


def test_every_writers_rows_agree_when_each_clock_reading_differs(
    catalogue: Catalogue,
) -> None:
    """A writer that took a row's time and its receipt's, or a stored
    result's and its event's, from two readings would be refused here."""
    config = _copier(catalogue, "ticking-source", _seed_custody_catalogue)("ticking")
    store = catalogue.store("ticking")
    with store.write() as tx:
        _grant_at_root(tx)
        tx.commit()
    actor = Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID)
    second = timedelta(seconds=1)
    facts = write_every_text(store, actor, "local", NOW + 9 * second, step=second)

    readings = count(1)

    def clock() -> datetime:
        return NOW + timedelta(hours=1) + next(readings) * second

    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=clock, uuid_factory=uuid4
    )
    authority = CairnAuthority(store, transactions, clock, uuid4, True, SecretScreen())
    # What the memory surface's ``correct`` calls, then each command again.
    correction = InvalidateFacts(
        (facts["session"],), "a correction", facts["session-second"]
    )
    ingest = IngestAssertion(
        Scope("local", (ScopeSegment("job", "stored-texts"),)),
        Classification.INTERNAL,
        SourceType.AGENT_CLAIM,
        (FactDraft("newer", None, None),),
    )
    supersedes = (Supersede((facts["replacement"],), "newer"),)
    keys = [uuid4() for _ in range(2)]
    for outcome in (Committed, Replayed):
        results = (
            authority.invalidate(
                actor,
                correction,
                idempotency_key=keys[0],
                correlation_id=uuid4(),
                expected_scope=Scope("local", ()),
                allow_own_supersession=True,
            ),
            authority.ingest(
                actor,
                ingest,
                idempotency_key=keys[1],
                correlation_id=uuid4(),
                supersedes=supersedes,
                reauthorise_at_commit=True,
            ),
        )
        for result in results:
            assert isinstance(result, outcome), result
    _verified(catalogue, config)


_FACT_TIME = "UPDATE facts SET valid_from = ? WHERE fact_id = ?"
_EARLY = "2026-08-01T00:00:00.000000Z"


@pytest.mark.parametrize(
    ("names", "statement", "value", "victim", "code"),
    [
        (("session",), DAMAGE["body"], b"x", "session-second", "session"),
        (("session",), _FACT_TIME, _EARLY, "session", "session"),
        (("session",), _FACT_TIME, _EARLY, "session-second", "session"),
        (
            ("session",),
            "UPDATE facts SET trust = ? WHERE fact_id = ?",
            "validated",
            "session",
            "session",
        ),
        (
            ("proposal-publication",),
            _FACT_TIME,
            _EARLY,
            "proposal-publication",
            "proposal",
        ),
        (
            ("proposal-publication",),
            "UPDATE facts SET derived_from = ? WHERE fact_id = ?",
            "ingested",
            "proposal-publication",
            "proposal",
        ),
        # The readable reason still answers for the command's digest.
        (("superseded",), DAMAGE["reason"], b"x", "superseded-second", "idempotency"),
        (
            ("superseded", "superseded-second"),
            "UPDATE fact_invalidations SET superseded_by = ? WHERE fact_id = ?",
            "ingested",
            "superseded",
            "idempotency",
        ),
        (
            ("superseded", "superseded-second"),
            "UPDATE fact_invalidations SET invalidated_at = ? WHERE fact_id = ?",
            "2026-09-05T12:00:00.000000Z",
            "superseded-second",
            "idempotency",
        ),
        (
            ("superseded", "superseded-second"),
            "UPDATE idempotency_records SET command_digest = ? WHERE original_event_id "
            "IN (SELECT event_id FROM audit_events WHERE action_code = 'invalidate') "
            "AND ? <> ''",
            bytes(32),
            "superseded",
            "idempotency",
        ),
    ],
    ids=[
        "session-other-body",
        "session-time",
        "session-other-time",
        "session-trust",
        "publication-time",
        "publication-link",
        "other-reason",
        "replacement-link",
        "invalidation-time",
        "command-digest",
    ],
)
def test_an_undecodable_text_hides_no_other_fault_of_its_command(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    names: tuple[str, ...],
    statement: str,
    value: object,
    victim: str,
    code: str,
) -> None:
    config, facts = texts
    bound = facts.get(value, value) if isinstance(value, str) else value
    _damaged(catalogue, texts, *names, also=((statement, (bound, facts[victim])),))
    with pytest.raises(VerificationError) as caught:
        verify_store(catalogue.store("texts"), INSTANCE_ID, stored_text="report")
    assert caught.value.code == (
        "idempotency_invalid" if code == "idempotency" else f"{code}_integrity_invalid"
    )


_RUNBOOK = Path(__file__).resolve().parents[2] / "docs/operations/postgres-store.md"


def test_the_guides_query_names_every_affected_fact_as_the_owner(
    catalogue: Catalogue, texts: tuple[CairnConfig, dict[str, str]]
) -> None:
    """The operations guide's own block, run as ``cairn_owner``, which may
    create nothing, holds the verifier's pattern and finds what it finds."""
    (query,) = [
        block
        for block in re.findall(
            r"^```sql\n(.*?)^```$", _RUNBOOK.read_text(), re.M | re.S
        )
        if "fact_invalidations" in block
    ]
    assert f"!~ '{UTF8_HEX}'" in query
    owner = catalogue.database("texts").owner

    def listed() -> list[tuple[str, str]]:
        with pg_connect(owner.conninfo()) as connection:
            assert connection.execute("SELECT current_user").fetchone() == (
                "cairn_owner",
            )
            return connection.execute(query).fetchall()

    assert listed() == []
    _damaged(catalogue, texts, *STORED_TEXTS)
    _, facts = texts
    assert listed() == sorted(
        ((STORED_TEXTS[name], fact) for name, fact in facts.items()),
        key=lambda row: (row[1], row[0]),
    )


_OTHER_REASONS = (
    "memory_disagreements",
    "memory_proposal_decisions",
    "memory_proposals",
    "memory_resolutions",
    "memory_session_abandonments",
)


@pytest.fixture
def reasons(
    catalogue: Catalogue, texts: tuple[CairnConfig, dict[str, str]]
) -> dict[str, tuple[tuple[str, str], ...]]:
    """``texts`` with a reason in every table of ``_OTHER_REASONS``, and what
    names its row."""
    config, _ = texts
    written = write_other_reasons(
        catalogue.store("texts"),
        Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID),
        "local",
        NOW + timedelta(seconds=9),
    )
    assert tuple(sorted(written)) == _OTHER_REASONS
    _verified(catalogue, config)
    return written


def _damage_reasons(
    catalogue: Catalogue,
    config: CairnConfig,
    reasons: dict[str, tuple[tuple[str, str], ...]],
    tables: tuple[str, ...],
) -> None:
    steps = tuple(
        (
            f"UPDATE {table} SET reason=? WHERE "
            + " AND ".join(f"{name}=?" for name, _ in reasons[table]),
            (b"\xff", *(value for _, value in reasons[table])),
        )
        for table in tables
    )
    _tamper(catalogue, config, "data", steps)


@pytest.mark.parametrize(
    "tables", [*((t,) for t in _OTHER_REASONS), _OTHER_REASONS], ids="+".join
)
def test_every_other_damaged_reason_is_served_named_and_accepted(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    reasons: dict[str, tuple[tuple[str, str], ...]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tables: tuple[str, ...],
) -> None:
    """The server starts, the scope index can be rebuilt, and ``cairn verify``
    names each row, as the guide's query does."""
    config, _ = texts
    (query,) = [
        block
        for block in re.findall(
            r"^```sql\n(.*?)^```$", _RUNBOOK.read_text(), re.M | re.S
        )
        if "memory_proposals" in block
    ]
    assert f"!~ '{UTF8_HEX}'" in query

    def listed() -> list[tuple[str, str]]:
        owner = catalogue.database("texts").owner
        with pg_connect(owner.conninfo()) as connection:
            return connection.execute(query).fetchall()

    assert listed() == []
    _damage_reasons(catalogue, config, reasons, tables)
    _served_store(catalogue, "texts", monkeypatch, lambda store: None)
    catalogue.rebuild_scope_index("texts", INSTANCE_ID)
    assert listed() == [
        (table, "/".join(value for _, value in reasons[table])) for table in tables
    ]
    found = {
        "bodies": 0,
        "reasons": 0,
        "facts": 0,
        "fact_ids": [],
        "other_reasons": len(tables),
        "others": [{"table": table, **dict(reasons[table])} for table in tables],
    }
    assert _cli_verify(catalogue, "texts", monkeypatch, capsys) == (
        4,
        {
            "status": "error",
            "code": "stored_text_unreadable",
            "unreadable_texts": found,
        },
    )
    status, printed = _cli_verify(
        catalogue, "texts", monkeypatch, capsys, "--accept-unreadable-texts"
    )
    assert (status, printed["status"]) == (0, "ok")
    assert printed["unreadable_texts"] == found


# With the reason of that table damaged: a further fault of the same row, its
# receipt or its event, and the code that names it at a start too.
_OTHER_FAULTS: dict[str, tuple[str, Step, str]] = {
    "disagreement-classification": (
        "memory_disagreements",
        ("UPDATE memory_disagreements SET classification='public'", ()),
        "memory_reference_invalid",
    ),
    "resolution-receipt": (
        "memory_resolutions",
        (
            "UPDATE memory_resolutions SET mutation_id="
            "(SELECT mutation_id FROM memory_disagreements)",
            (),
        ),
        "memory_audit_invalid",
    ),
    "resolution-time": (
        "memory_resolutions",
        (
            "UPDATE memory_resolutions SET recorded_at='2026-02-30T12:00:00.000000Z'",
            (),
        ),
        "memory_value_invalid",
    ),
    "proposal-digest": (
        "memory_proposals",
        ("UPDATE memory_proposals SET command_digest=?", (bytes(32),)),
        "proposal_integrity_invalid",
    ),
    "proposal-target": (
        "memory_proposals",
        (
            "UPDATE memory_proposals SET target_segments="
            '\'[{"id":"elsewhere","kind":"job"}]\'',
            (),
        ),
        "proposal_integrity_invalid",
    ),
    "rejection-digest": (
        "memory_proposal_decisions",
        (
            "UPDATE memory_proposal_decisions SET command_digest=? "
            "WHERE state='rejected'",
            (bytes(32),),
        ),
        "proposal_integrity_invalid",
    ),
    "abandonment-digest": (
        "memory_session_abandonments",
        (
            "UPDATE memory_session_operations SET command_digest=? "
            "WHERE operation='session-abandon'",
            (bytes(32),),
        ),
        "session_integrity_invalid",
    ),
    "abandonment-turn": (
        "memory_session_abandonments",
        (
            "UPDATE memory_session_turns SET attempt_id=session_id "
            "WHERE turn_id=(SELECT turn_id FROM memory_session_abandonments)",
            (),
        ),
        "session_integrity_invalid",
    ),
}


@pytest.mark.parametrize("fault", _OTHER_FAULTS)
def test_a_damaged_reason_excuses_no_other_fault_of_its_row(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    reasons: dict[str, tuple[tuple[str, str], ...]],
    fault: str,
) -> None:
    config, _ = texts
    table, step, code = _OTHER_FAULTS[fault]
    _damage_reasons(catalogue, config, reasons, (table,))
    store = catalogue.store("texts")
    verify_store(store, INSTANCE_ID, stored_text="skip")
    _tamper(catalogue, config, "data", (step,))
    for stored_text in ("skip", "refuse", "report"):
        with pytest.raises(VerificationError) as caught:
            verify_store(
                catalogue.store("texts"),
                INSTANCE_ID,
                stored_text=cast(Any, stored_text),
            )
        assert caught.value.code == code


def test_a_healthy_start_verifies_custody_and_never_runs_the_search_check(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server's start on delivered custody with search drift (no search
    row): its verification ran and passed, the application started, and
    the search check did not run (plan revision 9: ``cairn verify``
    only)."""
    config = custody("custody-search-not-at-start")
    name = config.paths.data.name
    _apply(catalogue, config, [_ordinary(_UNQUEUE, _copy())])
    runs = _search_runs(monkeypatch)
    verified: list[Any] = []
    real = verify_store

    def observed(*arguments: Any, **options: Any) -> Any:
        verified.append(real(*arguments, **options))
        return verified[-1]

    monkeypatch.setattr(composition, "verify_store", observed)
    served_config = served.configured(catalogue, name, INSTANCE_ID, attic=True)
    application, _ = served.composed(
        catalogue, name, lambda: composition.build_application(served_config)
    )

    async def run() -> bool:
        async with LifespanManager(application, startup_timeout=60):
            return application.state.catalogue_state is not None

    catalogue.hand_over(name)
    try:
        assert asyncio.run(run())
    finally:
        catalogue.hand_over(name)
    assert [report.evidence_count for report in verified] == [2]
    assert verified[0].attic_search is None
    assert runs == []


def test_a_successor_before_the_search_check_is_exit_3_catalogue_unavailable(
    catalogue: Catalogue,
    custody: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Custody verifies; then, before the search check's first read, the
    gate names another owner, as a successor's publication leaves it. That
    read is fenced and mapped to ``catalogue_unavailable``; the closing
    ownership probe then runs, after the fenced read, and finds this
    run's lease still held (only the gate was moved), so the mapped
    finding is what ``cairn verify`` reports: exit 3 with
    ``catalogue_unavailable``, not ``internal_error``. The order is
    recorded: the fenced search read, then the probe and what it found,
    then the CLI's result."""
    config = custody("custody-search-fenced")
    name = config.paths.data.name
    _apply(catalogue, config, [_ordinary(_UNQUEUE, _copy())])
    conninfo = catalogue.database(name).conninfo()
    real = verification._verify_attic_search
    real_probe = postgres_verifier.confirm_owned
    events: list[object] = []

    def after_custody(target: Any) -> Any:
        with pg_connect(conninfo) as admin:
            admin.execute("SET LOCAL session_replication_role = replica")
            admin.execute("UPDATE cairn.instance_gate SET epoch = epoch + 5")
        try:
            return real(target)
        except VerificationError as error:
            events.append(f"search fenced: {type(error.__cause__).__name__}")
            raise

    def probe(target: Any) -> None:
        try:
            real_probe(target)
        except postgres_verifier.PostgresUnavailable:
            events.append("probe: not owned")
            raise
        events.append("probe: owned")

    monkeypatch.setattr(verification, "_verify_attic_search", after_custody)
    monkeypatch.setattr(postgres_verifier, "confirm_owned", probe)
    events.append(_cli_verify(catalogue, name, monkeypatch, capsys))
    assert events == [
        "search fenced: StoreFenced",
        "probe: owned",
        (3, {"status": "error", "code": "catalogue_unavailable"}),
    ]


# --- The reads that grow with the catalogue ------------------------------------------

# The tables that gain a row with a memory's read or write, or keep one for it.
_GROWING = {
    "assertions",
    "audit_events",
    "evidence_records",
    "fact_invalidations",
    "facts",
    "idempotency_records",
    "memory_disagreements",
    "memory_resolutions",
    "projection_outbox",
}


def _every_row(
    catalogue: Catalogue, config: CairnConfig, facts: dict[str, str]
) -> None:
    """More than two rows in each of ``_GROWING``."""
    store = catalogue.store(config.paths.data.name)
    now = NOW + timedelta(seconds=20)
    actor = Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: now, uuid_factory=uuid4
    )
    memory = CairnMemory(store, transactions, lambda: now, uuid4, SecretScreen())
    job = Scope("local", (ScopeSegment("job", "stored-texts"),))
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        (evidence,) = connection.execute(
            "SELECT e.evidence_id FROM evidence_records e "
            "JOIN facts f ON f.assertion_id = e.assertion_id WHERE f.fact_id = ?",
            (facts["ingested"],),
        ).fetchone()
    pairs = [("ingested", "withdrawn"), ("superseded", "replacement")]
    pairs.append(("superseded-second", "proposal-source"))
    for left, right in pairs:
        disagreement = memory.disagree(
            actor,
            Disagree(
                job,
                UUID(facts[left]),
                UUID(facts[right]),
                Classification.INTERNAL,
                "accounts differ",
            ),
            idempotency_key=uuid4(),
            correlation_id=uuid4(),
        )
        assert isinstance(disagreement, Committed)
        resolution = memory.resolve(
            actor,
            Resolve(
                job,
                disagreement.value.relationship_id,
                UUID(evidence),
                None,
                "neither",
            ),
            idempotency_key=uuid4(),
            correlation_id=uuid4(),
        )
        assert isinstance(resolution, Committed)


def _every_other_row(
    catalogue: Catalogue, config: CairnConfig, facts: dict[str, str]
) -> None:
    """A row in each paged table that neither ``texts`` nor ``_every_row``
    fills, each by its own writer but the Attic's copy."""
    store = catalogue.store(config.paths.data.name)
    now = NOW + timedelta(seconds=20)
    actor = Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: now, uuid_factory=uuid4
    )
    screen = SecretScreen()
    authority = CairnAuthority(store, transactions, lambda: now, uuid4, True, screen)
    root = Scope("local", ())
    described = authority.ingest(
        actor,
        IngestAssertion(
            root,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("described", None, None),),
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
        descriptors=(Descriptors(subject="a subject"),),
    )
    assert isinstance(described, Committed)
    assert derive_descriptors._write(
        transactions,
        realm="local",
        principal=_CUSTODY_AGENT_ID,
        recipe=derive_descriptors.DESCRIPTORS_V1.name,
        fact_id=facts["ingested"],
        descriptor=b'{"subject":"derived"}',
        correlation=uuid4(),
    )
    _tamper(catalogue, config, "ordinary", (_copy(),))
    sessions = CairnSessions(store, transactions, lambda: now, uuid4, screen, authority)

    def call(method: str, command: Any) -> Any:
        result = getattr(sessions, method)(
            actor, command, idempotency_key=uuid4(), correlation_id=uuid4()
        )
        assert isinstance(result, Committed), result
        return result.value

    session, turn = uuid4(), uuid4()
    opened = session_types.OpenSession(root, session, Classification.INTERNAL)
    call("open", opened)
    call("begin", session_types.BeginTurn(root, session, turn, uuid4()))
    call("abandon", session_types.AbandonTurn(root, session, turn, "given up"))
    visit = call("issue_visit", session_types.IssueVisit(root, session)).visit_id
    call("acknowledge_visit", session_types.AcknowledgeVisit(root, session, visit))


def _rows_read(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[int]]:
    """How many rows each statement gives that reads a table of ``_GROWING``
    first, by table, from here on."""
    read: dict[str, list[int]] = {}
    execute = postgres_store._Connection.execute

    def recording(self: Any, sql: str, parameters: Any = (), /) -> Any:
        result = execute(self, sql, parameters)
        table = re.match(r"SELECT .*? FROM ([a-z_]+)", sql)
        if table is not None and table[1] in _GROWING:
            read.setdefault(table[1], []).append(result._result.ntuples)
        return result

    monkeypatch.setattr(postgres_store._Connection, "execute", recording)
    return read


def test_no_statement_reads_more_than_a_page_of_a_table_that_grows(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With pages of two rows the report is that of pages of 256, for the
    verifier with its session and proposal checks and for the rebuild."""
    config, facts = texts
    name = config.paths.data.name
    _every_row(catalogue, config, facts)
    whole = _verified(catalogue, config)
    for module, bound in (
        (verification, "_PAGE_ROWS"),
        (verification, "READ_ROWS"),
        (custody_binding, "READ_ROWS"),
        (session_verification, "_PAGE_ROWS"),
        (proposal_verification, "_READ_ROWS"),
    ):
        monkeypatch.setattr(module, bound, 2)
    read = _rows_read(monkeypatch)
    assert _verified(catalogue, config) == whole
    assert read.keys() == _GROWING
    assert {table: max(rows) for table, rows in read.items()} == dict.fromkeys(
        _GROWING, 2
    )
    # Each table holds more than a page.
    assert min(map(sum, read.values())) > 2
    read.clear()
    catalogue.rebuild_scope_index(name, INSTANCE_ID)
    assert max(map(max, read.values())) == 2
    assert _verified(catalogue, config) == whole


def _twin(
    catalogue: Catalogue, config: CairnConfig, table: str, where: str = "true"
) -> None:
    """A second copy of a row of ``table``, which its unique indexes
    let in while the server took them for others."""
    unique = "indrelid = %s::pg_catalog.regclass AND indisunique"
    conninfo = catalogue.database(config.paths.data.name).conninfo()
    name = f"cairn.{table}"
    with pg_connect(conninfo, autocommit=True) as admin:
        admin.execute("SET session_replication_role = replica")
        indexes = [
            row[0]
            for row in admin.execute(
                f"SELECT indexrelid FROM pg_catalog.pg_index WHERE {unique}", (name,)
            )
        ]
        flag = (
            "UPDATE pg_catalog.pg_index SET indisunique = %s WHERE indexrelid = ANY(%s)"
        )
        admin.execute(flag, (False, indexes))
        admin.execute(
            sql.SQL(
                "INSERT INTO {0} OVERRIDING SYSTEM VALUE SELECT * FROM {0} "
                "WHERE {1} LIMIT 1"
            ).format(sql.Identifier("cairn", table), sql.SQL(where))
        )
        admin.execute(flag, (True, indexes))


# What the verifier finds where a table that it reads in pages holds a row twice.
# Not here: the tables of ``_REFUSED_BY_ANOTHER``, where a check that does not
# depend on the count refuses the second row first.
_SECOND_ROW = {
    "assertions": "custody_value_invalid",
    "attic_payloads": "custody_value_invalid",
    "audit_events": "audit_event_invalid",
    "evidence_outbox": "custody_value_invalid",
    "evidence_records": "custody_value_invalid",
    "fact_descriptors": "custody_value_invalid",
    "fact_invalidations": "custody_value_invalid",
    "facts": "custody_value_invalid",
    "idempotency_records": "idempotency_invalid",
    "memory_disagreements": "memory_audit_invalid",
    "memory_proposal_decisions": "proposal_integrity_invalid",
    "memory_proposals": "proposal_integrity_invalid",
    "memory_resolutions": "memory_audit_invalid",
    "memory_session_operations": "session_integrity_invalid",
    "projection_outbox": "custody_value_invalid",
    "text_hashes": "custody_value_invalid",
}
_REFUSED_BY_ANOTHER = {
    "fact_derived_descriptors",
    "memory_session_abandonments",
    "memory_session_acknowledgements",
    "memory_session_commit_claims",
    "memory_session_preparations",
    "memory_session_terminals",
    "memory_session_turns",
    "memory_session_visits",
    "memory_sessions",
}
_BY_MUTATION = sorted(
    table
    for table in paged_reads.COUNTED
    if table.startswith(("memory_session", "memory_proposal"))
)


def test_every_counted_table_has_its_second_row() -> None:
    assert _SECOND_ROW.keys() | _REFUSED_BY_ANOTHER == paged_reads.COUNTED.keys()


@pytest.mark.parametrize("table", _SECOND_ROW)
def test_a_second_row_at_the_last_key_of_a_page_is_refused(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    """With a unique index that does not hold, the page after it begins
    beyond both rows."""
    config, facts = texts
    _every_row(catalogue, config, facts)
    _every_other_row(catalogue, config, facts)
    monkeypatch.setattr(verification, "_PAGE_ROWS", 1)
    monkeypatch.setattr(session_verification, "_PAGE_ROWS", 1)
    _verified(catalogue, config)
    _twin(catalogue, config, table)
    assert _finding(catalogue, config).code == _SECOND_ROW[table]


@pytest.mark.parametrize("table", _BY_MUTATION)
def test_a_second_row_of_a_session_or_proposal_table_is_not_missed(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    config, facts = texts
    _every_other_row(catalogue, config, facts)
    monkeypatch.setattr(session_verification, "_PAGE_ROWS", 1)
    store = catalogue.store(config.paths.data.name)
    with store.read() as reading:
        whole = session_verification.table_rows(reading, table)
    assert whole and len({row["mutation_id"] for row in whole}) == len(whole)
    _twin(catalogue, config, table)
    with store.read() as reading, pytest.raises(paged_reads.RowsUnread):
        session_verification.table_rows(reading, table)


@pytest.mark.parametrize("table", ["facts", "fact_invalidations"])
def test_the_unreadable_text_reads_miss_no_row(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    """Alone, because custody refuses the second row before them."""
    config, _ = texts
    monkeypatch.setattr(verification, "_PAGE_ROWS", 1)
    with catalogue.store(config.paths.data.name).read() as reading:
        assert verification._unreadable_texts(reading, True).facts == 0
    _twin(catalogue, config, table)
    with catalogue.store(config.paths.data.name).read() as reading:
        with pytest.raises(VerificationError) as caught:
            verification._unreadable_texts(reading, True)
    assert caught.value.code == "custody_value_invalid"
    assert isinstance(caught.value.__cause__, paged_reads.RowsUnread)


@pytest.mark.parametrize("sqlstate", ["57014", None])
def test_no_statement_that_was_not_run_is_a_finding(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    sqlstate: str | None,
) -> None:
    """Every statement of a verification, failed in turn: a timeout is
    ``catalogue_unavailable`` at each, and any other failure at none."""
    config, facts = texts
    _every_row(catalogue, config, facts)
    _every_other_row(catalogue, config, facts)
    execute = postgres_store._Connection.execute
    sent: dict[Any, None] = {}
    failing: list[Any] = [None]

    def recording(self: Any, text: str, parameters: Any = (), /) -> Any:
        shape = normalise(text)[0]
        sent[shape] = None
        if shape == failing[0]:
            _Failing(sqlstate).execute()
        return execute(self, text, parameters)

    monkeypatch.setattr(postgres_store._Connection, "execute", recording)
    _verified(catalogue, config)
    codes: dict[Any, str] = {}
    for shape in tuple(sent):
        failing[0] = shape
        codes[shape] = _finding(catalogue, config).code
    unavailable = {s for s, code in codes.items() if code == "catalogue_unavailable"}
    assert unavailable == (set() if sqlstate is None else set(codes))
    # Each table is counted and read.
    assert len(codes) > 2 * len(paged_reads.COUNTED)


@pytest.fixture
def ranged(
    catalogue: Catalogue, texts: tuple[CairnConfig, dict[str, str]]
) -> CairnConfig:
    """Two or more rows in each table that has payload ranges."""
    config, facts = texts
    _every_row(catalogue, config, facts)
    _every_other_row(catalogue, config, facts)
    _tamper(catalogue, config, "ordinary", (_record(_TAMPER_ID), _copy(_TAMPER_ID)))
    described = _custody_authority(
        catalogue.store(config.paths.data.name), 0x60000000, NOW + timedelta(seconds=20)
    ).ingest(
        Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID),
        IngestAssertion(
            _CUSTODY_SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("described too", None, None),),
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
        descriptors=(Descriptors(subject="another subject"),),
    )
    assert isinstance(described, Committed)
    return config


# Each payload table's page read, and which of its columns is the length.
_RANGED = {
    "fact_descriptors": ("_descriptor_page", 1),
    "evidence_outbox": ("_outbox_page", 4),
    "attic_payloads": ("_attic_page", 2),
}


@pytest.mark.parametrize("table", _RANGED)
def test_a_row_that_only_the_range_reads_is_damage_within_one_snapshot(
    catalogue: Catalogue,
    ranged: CairnConfig,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    """The page's index misses a row that the range finds. The rebuild has no
    snapshot, so the row can be a new one there."""
    name, _ = _RANGED[table]
    read_page = getattr(verification, name)
    _verified(catalogue, ranged)
    monkeypatch.setattr(
        verification,
        name,
        lambda connection, after: read_page(connection, after)[after is None :],
    )
    finding = _finding(catalogue, ranged)
    assert finding.code == "custody_value_invalid"
    assert isinstance(finding, verification._RangeDiffers)
    with pytest.raises(VerificationError) as caught:
        catalogue.rebuild_scope_index(ranged.paths.data.name, INSTANCE_ID)
    assert caught.value.code == "catalogue_unavailable"


@pytest.mark.parametrize("rebuild", [False, True], ids=["verify", "rebuild"])
def test_a_second_attic_row_of_another_length_is_damage(
    catalogue: Catalogue,
    ranged: CairnConfig,
    monkeypatch: pytest.MonkeyPatch,
    rebuild: bool,
) -> None:
    """On one page with the row of its key: the range between the two is
    empty."""
    read_page = verification._attic_page

    def twice(connection: Any, after: object) -> list[Any]:
        page = read_page(connection, after)
        if after is not None:
            return page
        key, evidence_id, length, digest_length = page[0]
        return [(key, evidence_id, length + 1, digest_length), *page]

    monkeypatch.setattr(verification, "_attic_page", twice)
    check = catalogue.rebuild_scope_index if rebuild else catalogue.verify
    with pytest.raises(VerificationError) as caught:
        check(ranged.paths.data.name, INSTANCE_ID)
    assert caught.value.code == "custody_payload_invalid"


# A damage that a check finds and reads on after, the table that it counts
# later, and the code.
_FOUND = {
    "attic-unexpected": (
        "UPDATE evidence_records SET payload_length = NULL, external_uri = "
        "'https://example.test/moved', assertion_id = NULL "
        f"WHERE evidence_id = '{_TAMPER_ID}'",
        "attic_payloads",
        "custody_payload_unexpected",
    ),
    "attic-invalid": (
        "UPDATE attic_payloads SET digest = sha256('other')",
        "attic_payloads",
        "custody_payload_invalid",
    ),
    "opinion-reason": (
        "UPDATE memory_disagreements SET reason = '\\xff'",
        "memory_resolutions",
        "stored_text_unreadable",
    ),
    "body": (
        "UPDATE facts SET body = '\\xff'",
        "fact_invalidations",
        "stored_text_unreadable",
    ),
    "audit-row": (
        "UPDATE audit_events SET action_code = 'altered' WHERE sequence = 1",
        "audit_events",
        "audit_projection_invalid",
    ),
}


def _damaged_by(catalogue: Catalogue, config: CairnConfig, statement: str) -> None:
    conninfo = catalogue.database(config.paths.data.name).conninfo()
    with pg_connect(conninfo, autocommit=True) as admin:
        admin.execute("SET session_replication_role = replica")
        admin.execute("SET search_path = cairn, pg_catalog")
        assert admin.execute(statement).rowcount


def _timed_out_last(
    monkeypatch: pytest.MonkeyPatch, table: str, *, writing: bool = False
) -> list[str]:
    """From here on, the last count of ``table`` in a verification that
    finishes times out, as in a write transaction with ``writing``. The list
    returned holds that count once it has timed out."""
    execute = postgres_store._Connection.execute
    sent: list[str] = []
    timed_out: list[str] = []
    # An earlier check counts these before the stored-text check does.
    last = 2 if table in ("facts", "fact_invalidations", *_OTHER_REASONS) else 1

    def failing(self: Any, text: str, parameters: Any = (), /) -> Any:
        if text.startswith(f"SELECT count(*) FROM {table} "):
            sent.append(text)
            if len(sent) == last:
                timed_out.append(text)
                if writing:
                    raise StoreContention("57014")
                _Failing("57014").execute()
        return execute(self, text, parameters)

    monkeypatch.setattr(postgres_store._Connection, "execute", failing)
    return timed_out


@pytest.mark.parametrize("damage", _FOUND)
def test_damage_that_was_found_goes_before_a_timeout_after_it(
    catalogue: Catalogue,
    ranged: CairnConfig,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    statement, table, code = _FOUND[damage]
    _damaged_by(catalogue, ranged, statement)
    assert _finding(catalogue, ranged).code == code
    with monkeypatch.context() as patch:
        timed_out = _timed_out_last(patch, table)
        assert _finding(catalogue, ranged).code == code
        assert timed_out
    if damage in ("body", "opinion-reason"):
        # The rebuild does not make this check.
        return
    timed_out = _timed_out_last(monkeypatch, table, writing=True)
    with pytest.raises(VerificationError) as caught:
        catalogue.rebuild_scope_index(ranged.paths.data.name, INSTANCE_ID)
    assert caught.value.code == code
    assert timed_out


@pytest.mark.parametrize("table", _OTHER_REASONS)
def test_a_damaged_reason_is_named_when_the_count_of_its_table_times_out(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    reasons: dict[str, tuple[tuple[str, str], ...]],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    config, _ = texts
    _damage_reasons(catalogue, config, reasons, (table,))
    timed_out = _timed_out_last(monkeypatch, table)
    finding = _finding(catalogue, config)
    assert timed_out
    assert isinstance(finding, verification.UnreadableTextError)
    assert finding.unreadable.others == ((table, reasons[table]),)


def test_a_wrong_text_hash_goes_before_a_timeout_after_it(
    catalogue: Catalogue, ranged: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bodies' hashes are read first; the read of the reasons' times out."""
    _damaged_by(catalogue, ranged, "UPDATE text_hashes SET sha256 = sha256('other')")
    read_page = verification._hash_page
    late: list[str] = []

    def failing(connection: Any, text: str, after: str | None) -> list[Any]:
        if text == "reason":
            late.append(text)
            _Failing("57014").execute()
        return read_page(connection, text, after)

    monkeypatch.setattr(verification, "_hash_page", failing)
    finding = _finding(catalogue, ranged)
    assert late
    assert isinstance(finding, verification.TextHashError)
    assert {(text, fault) for _, text, fault in finding.faults} == {("body", "wrong")}


@pytest.mark.parametrize("rebuild", [False, True], ids=["verify", "rebuild"])
def test_a_key_twice_in_one_range_is_damage(
    catalogue: Catalogue,
    ranged: CairnConfig,
    monkeypatch: pytest.MonkeyPatch,
    rebuild: bool,
) -> None:
    """In the rebuild too: both rows come from one read."""
    matched = verification._matched
    monkeypatch.setattr(
        verification,
        "_matched",
        lambda rows, span: matched([*rows[:1], *rows], span),
    )
    check = catalogue.rebuild_scope_index if rebuild else catalogue.verify
    with pytest.raises(VerificationError) as caught:
        check(ranged.paths.data.name, INSTANCE_ID)
    assert caught.value.code == "custody_value_invalid"


def test_a_check_that_accepts_unreadable_texts_has_to_finish(
    catalogue: Catalogue, ranged: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _damaged_by(catalogue, ranged, "UPDATE facts SET body = '\\xff'")
    store = catalogue.store(ranged.paths.data.name)
    report = verify_store(store, INSTANCE_ID, stored_text="report")
    assert report.unreadable_texts is not None
    timed_out = _timed_out_last(monkeypatch, "fact_invalidations")
    with pytest.raises(VerificationError) as caught:
        verify_store(store, INSTANCE_ID, stored_text="report")
    assert caught.value.code == "catalogue_unavailable"
    assert timed_out


def test_no_paged_read_of_a_later_check_misses_a_row(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored results of some operations and the publications of a fact:
    every row, a page at a time, or ``RowsUnread``."""
    config, facts = texts
    name = config.paths.data.name
    source = facts["proposal-source"]
    with pg_connect(catalogue.database(name).conninfo(), autocommit=True) as admin:
        admin.execute("SET session_replication_role = replica")
        # Two more proposals, of other sources: a batch for each.
        others = [facts["ingested"], facts["replacement"]]
        for other in others:
            admin.execute(
                "INSERT INTO cairn.memory_proposals SELECT "
                "(pg_catalog.jsonb_populate_record(p, pg_catalog.jsonb_build_object("
                "'proposal_id', %s::text, 'mutation_id', %s::text, "
                "'source_fact_id', %s::text))).* FROM cairn.memory_proposals p LIMIT 1",
                (str(uuid4()), str(uuid4()), other),
            )
        for origin in (source, source, source, *others):
            admin.execute(
                "INSERT INTO cairn.facts SELECT (pg_catalog.jsonb_populate_record("
                "f, pg_catalog.jsonb_build_object('fact_id', %s::text, "
                "'derived_from', %s::text))).* FROM cairn.facts f "
                "WHERE derived_from IS NOT NULL LIMIT 1",
                (str(uuid4()), origin),
            )
        held = "SELECT mutation_id FROM cairn.idempotency_records"
        stored = {row[0] for row in admin.execute(held)}
        held = "SELECT DISTINCT source_fact_id FROM cairn.memory_proposals"
        sources = {row[0] for row in admin.execute(held)}
        held = "SELECT fact_id FROM cairn.facts WHERE derived_from = ANY(%s)"
        published = sorted(row[0] for row in admin.execute(held, (list(sources),)))
        held = "SELECT DISTINCT operation FROM cairn.idempotency_records"
        operations = [row[0] for row in admin.execute(held)]
    monkeypatch.setattr(session_verification, "_PAGE_ROWS", 1)
    monkeypatch.setattr(proposal_verification, "_READ_ROWS", 1)
    read = _rows_read(monkeypatch)
    sent: list[str] = []
    execute = postgres_store._Connection.execute

    def recording(self: Any, text: str, parameters: Any = (), /) -> Any:
        sent.append(text)
        return execute(self, text, parameters)

    monkeypatch.setattr(postgres_store._Connection, "execute", recording)
    with catalogue.store(name).read() as reading:
        rows = proposal_verification._publications(reading, sources)
        assert sorted(row["fact_id"] for row in rows) == published
        assert len(published) >= 5
        records = session_verification.operation_records(reading, operations)
        assert records.keys() == stored
    assert {table: max(rows) for table, rows in read.items()} == {
        "facts": 1,
        "idempotency_records": 1,
    }
    # Each count reads its table whole, so there is one, whatever the number of
    # batches and pages.
    assert len(sources) >= 3
    assert sum("count(*)" in text for text in sent) == 2
    _twin(catalogue, config, "idempotency_records")
    _twin(catalogue, config, "facts", f"derived_from = '{source}'")
    with catalogue.store(name).read() as reading:
        with pytest.raises(paged_reads.RowsUnread):
            session_verification.operation_records(reading, operations)
        with pytest.raises(paged_reads.RowsUnread):
            proposal_verification._publications(reading, sources)


def test_the_rows_of_a_table_are_counted_without_its_indexes(
    catalogue: Catalogue,
    texts: tuple[CairnConfig, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even where the planner may not choose to read a table whole, no count
    has another plan: an index that lost a row would hide it from both."""
    config, facts = texts
    name = config.paths.data.name
    counts: list[tuple[str, tuple[Any, ...]]] = []
    execute = postgres_store._Connection.execute

    def recording(self: Any, text: str, parameters: Any = (), /) -> Any:
        if re.match(r"SELECT count\(\*\) FROM ", text):
            counts.append((text, tuple(parameters)))
        return execute(self, text, parameters)

    monkeypatch.setattr(postgres_store._Connection, "execute", recording)
    _verified(catalogue, config)
    counted = {re.split(r"\s", text)[3] for text, _ in counts}
    assert counted == set(paged_reads.COUNTED)
    # Each table, two sets of operations and the publications.
    assert len({text for text, _ in counts}) == len(counted) + 2 + 1
    with pg_connect(catalogue.database(name).conninfo(), autocommit=True) as admin:
        admin.execute("SET search_path = cairn, pg_catalog")
        # An index-only scan needs the visibility map.
        admin.execute("VACUUM ANALYZE")
        admin.execute("SET enable_seqscan = off")

        def plan(text: str, parameters: tuple[Any, ...] = ()) -> str:
            explained = admin.execute(
                "EXPLAIN " + text.replace("?", "%s"),
                parameters,
            )
            return "\n".join(row[0] for row in explained)

        assert "Index Only Scan" in plan("SELECT count(*) FROM audit_events")
        for text, parameters in counts:
            assert "Seq Scan" in plan(text, parameters), text
            assert "Index" not in plan(text, parameters), text


@pytest.mark.parametrize(
    "operation", ["invalidate", "memory-disagree", "memory-resolve"]
)
def test_a_later_event_of_another_action_that_claims_a_mutation_is_refused(
    catalogue: Catalogue, texts: tuple[CairnConfig, dict[str, str]], operation: str
) -> None:
    """No other event may name the mutation, whatever its action."""
    config, facts = texts
    _every_row(catalogue, config, facts)
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        (mutation,) = connection.execute(
            "SELECT mutation_id FROM idempotency_records WHERE operation = ? LIMIT 1",
            (operation,),
        ).fetchone()
    _append(catalogue, config, replace(_note(), mutation_id=UUID(mutation)))
    assert _finding(catalogue, config).code == "idempotency_invalid"


def test_an_ingest_event_that_names_no_mutation_is_judged_at_a_turns_key(
    catalogue: Catalogue, texts: tuple[CairnConfig, dict[str, str]]
) -> None:
    """The verifier keeps it among the events of the later checks, and only
    the session check finds it."""
    config, facts = texts
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        principal, key = connection.execute(
            "SELECT r.principal_id, r.idempotency_key FROM idempotency_records r "
            "JOIN memory_session_terminals t ON t.custody_mutation_id = r.mutation_id "
            "JOIN facts f ON f.assertion_id = t.custody_assertion_id "
            "WHERE f.fact_id = ?",
            (facts["session"],),
        ).fetchone()
    # At a key of no turn it is nobody's.
    event = replace(
        _note("ingest", ActionKind.ADMINISTRATION), principal_id=UUID(principal)
    )
    _append(catalogue, config, replace(event, idempotency_key=uuid4()))
    _verified(catalogue, config)
    _append(catalogue, config, replace(event, idempotency_key=UUID(key)))
    assert _finding(catalogue, config).code == "session_integrity_invalid"


# --- Forged shapes that agree with every row ----------------------------------

_COMMITTED_ONCE = {
    "invalidate": "cairn.authority.invalidation/v1",
    "memory-disagree": "cairn.memory.relationship/v1",
    "memory-resolve": "cairn.memory.relationship/v1",
}


@pytest.fixture(params=["bound", "unbound"])
def written(
    catalogue: Catalogue,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> CairnConfig:
    """Every writer's rows, by this release's writers and by those of a release
    before ``cairn.audit/v3``."""
    if request.param == "unbound":
        bind_nothing(monkeypatch)
    config, facts = request.getfixturevalue("texts")
    _every_row(catalogue, config, facts)
    _every_other_row(catalogue, config, facts)
    report = _verified(catalogue, config)
    assert (report.unbound_write_count > 0) == (request.param == "unbound")
    return cast(CairnConfig, config)


def _own_commit(catalogue: Catalogue, config: CairnConfig, action: str) -> AuditDraft:
    """A committed ``action`` that no ingest made: a correction's event names
    its parent, which a replay may not, and which judges its stored result."""
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        rows = connection.execute(
            "SELECT canonical_event FROM audit_events WHERE action_code = ? "
            "ORDER BY sequence",
            (action,),
        ).fetchall()
    drafts = [parse_canonical_audit_bytes(raw).draft for (raw,) in rows]
    return next(
        draft
        for draft in drafts
        if draft.mutation_id is not None and draft.parent_mutation_id is None
    )


@pytest.mark.parametrize("action", _COMMITTED_ONCE)
def test_a_second_event_that_commits_one_mutation_is_refused(
    catalogue: Catalogue, written: CairnConfig, action: str
) -> None:
    """Correctly chained, under its own event identity, and equal otherwise."""
    draft = _own_commit(catalogue, written, action)
    # A replay of the same mutation is honest.
    replay = replace(
        draft,
        reason_code="idempotent_replay",
        mutation_id=None,
        replay_of_mutation_id=draft.mutation_id,
        custody_digest=None,
    )
    _append(catalogue, written, replay)
    _verified(catalogue, written)
    _append(catalogue, written, draft)
    assert _finding(catalogue, written).code == "idempotency_invalid"


@pytest.mark.parametrize("operation", _COMMITTED_ONCE)
def test_a_stored_result_under_another_schema_is_refused(
    catalogue: Catalogue, written: CairnConfig, operation: str
) -> None:
    own = _own_commit(catalogue, written, operation).mutation_id
    change = "UPDATE idempotency_records SET result_schema = ? WHERE mutation_id = ?"
    _tamper(catalogue, written, "data", ((change, ("cairn.another/v1", str(own))),))
    assert _finding(catalogue, written).code == "idempotency_invalid"


def test_an_assertion_that_no_event_names_is_refused(
    catalogue: Catalogue, written: CairnConfig
) -> None:
    copy = (
        "INSERT INTO assertions SELECT ?, realm_id, scope_segments, classification, "
        "source_type, principal_id, observed_at, metadata, recorded_at "
        "FROM assertions LIMIT 1",
        (str(_TAMPER_ID),),
    )
    _tamper(catalogue, written, "ordinary", (copy,))
    assert _finding(catalogue, written).code == "custody_assertion_unaccounted"


# --- From an event to its rows ------------------------------------------------


def _deleted(catalogue: Catalogue, config: CairnConfig, *statements: str) -> None:
    for statement in statements:
        _damaged_by(catalogue, config, f"DELETE FROM {statement}")


@pytest.mark.parametrize(
    "tables", [("memory_resolutions",), ("memory_resolutions", "memory_disagreements")]
)
def test_an_opinion_whose_row_is_gone_is_missed(
    catalogue: Catalogue, written: CairnConfig, tables: tuple[str, ...]
) -> None:
    """Its event and its stored result are still there."""
    _deleted(catalogue, written, *tables)
    assert _finding(catalogue, written).code == "memory_audit_invalid"


def test_one_opinion_of_several_that_is_gone_is_missed(
    catalogue: Catalogue, written: CairnConfig
) -> None:
    last = "(SELECT max(relationship_id) FROM memory_resolutions)"
    _deleted(catalogue, written, f"memory_resolutions WHERE relationship_id = {last}")
    assert _finding(catalogue, written).code == "memory_audit_invalid"


# What is deleted of the last ingest or of a withdrawal, and the code: that of
# the check for a write of a release before ``cairn.audit/v3``, and that of the
# digest for any other. No digest covers an evidence record. The digest finds
# a bound fact or invalidation without the check: those cases are controls.
_LOST = {
    "fact-and-assertion": (
        ("text_hashes", "projection_outbox", "facts", "assertions"),
        "custody_reference_invalid",
        "custody_binding_mismatch",
    ),
    "evidence": (
        ("evidence_outbox", "evidence_records"),
        "custody_reference_invalid",
        "custody_reference_invalid",
    ),
    "invalidation": (
        ("fact_invalidations",),
        "custody_reference_invalid",
        "custody_binding_mismatch",
    ),
    "invalidation-and-result": (
        ("fact_invalidations", "idempotency_records"),
        "custody_reference_invalid",
        "custody_binding_mismatch",
    ),
}


@pytest.mark.parametrize("lost", _LOST)
def test_a_row_that_a_committed_write_names_and_that_is_gone_is_missed(
    catalogue: Catalogue, written: CairnConfig, lost: str
) -> None:
    now = NOW + timedelta(seconds=25)
    store = catalogue.store(written.paths.data.name)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: now, uuid_factory=uuid4
    )
    authority = CairnAuthority(
        store, transactions, lambda: now, uuid4, True, SecretScreen()
    )
    outcome = authority.ingest(
        Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID),
        IngestAssertion(
            Scope("local", ()),
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("one that nothing refers to", None, None),),
            evidence_payload=b"nor to this" if lost == "evidence" else None,
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    assert isinstance(outcome, Committed)
    unbound = _verified(catalogue, written).unbound_write_count > 0
    withdrawal = _own_commit(catalogue, written, "invalidate")
    (withdrawn,) = withdrawal.affected_fact_ids
    fact = withdrawn if "invalidation" in lost else outcome.value.fact_ids[0]
    where = {
        "assertions": ("assertion_id", outcome.value.assertion_id),
        "evidence_outbox": ("evidence_id", outcome.value.evidence_id),
        "evidence_records": ("evidence_id", outcome.value.evidence_id),
        "idempotency_records": ("mutation_id", withdrawal.mutation_id),
    }
    tables, code, bound_code = _LOST[lost]
    for table in tables:
        # Only a bound write kept hashes.
        if table == "text_hashes" and unbound:
            continue
        column, identity = where.get(table, ("fact_id", fact))
        _deleted(catalogue, written, f"{table} WHERE {column} = '{identity}'")
    assert _finding(catalogue, written).code == (code if unbound else bound_code)


def test_a_row_that_is_gone_goes_before_a_timeout_after_it(
    catalogue: Catalogue, written: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The custody checks miss it, and wait for the digests to name it."""
    (fact,) = _own_commit(catalogue, written, "invalidate").affected_fact_ids
    _deleted(catalogue, written, f"fact_invalidations WHERE fact_id = '{fact}'")
    timed_out = _timed_out_last(monkeypatch, "memory_sessions")
    assert _finding(catalogue, written).code == "custody_reference_invalid"
    assert timed_out


def _administration(
    catalogue: Catalogue, name: str, clock: Callable[[], datetime]
) -> CairnAdministration:
    store = catalogue.store(name)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=clock, uuid_factory=uuid4
    )
    return CairnAdministration(
        store, transactions, clock, uuid4, secrets.token_bytes, SecretScreen()
    )


@pytest.fixture
def administered(
    catalogue: Catalogue,
) -> tuple[CairnConfig, dict[str, tuple[str, str, UUID]]]:
    """A realm of the product's own bootstrap and recovery, then every
    administration command. By name: the table, the key column and the identity
    of a row that nothing refers to."""
    config = _copier(catalogue, "admin-source", _seed_custody_catalogue)("admin")
    now = NOW + timedelta(seconds=9)

    def clock() -> datetime:
        return now

    options: dict[str, Any] = {
        "realm_id": "second",
        "clock": clock,
        "uuid_factory": uuid4,
        "entropy": secrets.token_bytes,
    }
    boot = served.bootstrap(catalogue, "admin", INSTANCE_ID, label="chief", **options)
    regained = served.recover(
        catalogue,
        "admin",
        INSTANCE_ID,
        principal_id=None,
        label="deputy",
        **options,
    )
    administration = _administration(catalogue, "admin", clock)
    chief = Actor(principal_id=boot.principal_id, credential_id=boot.credential_id)

    def call(method: str, command: Any) -> Any:
        """The command, its replay and a refusal of the same key."""
        key = uuid4()
        run = getattr(administration, method)
        first, again = (
            run(chief, command, idempotency_key=key, correlation_id=uuid4())
            for _ in range(2)
        )
        assert isinstance(first, Committed), first
        assert isinstance(again, Replayed), again
        return first.value

    kind = PrincipalKind.WORKLOAD
    worker = call("create_principal", CreatePrincipal("second", kind, "worker"))
    unused = call("create_principal", CreatePrincipal("second", kind, "unused"))
    idle = call("create_principal", CreatePrincipal("second", kind, "idle"))
    until = NOW + timedelta(days=30)
    internal = Classification.INTERNAL
    grant = CreateGrant(
        "second",
        ProposedGrant(
            principal_id=worker.principal_id,
            realm_id="second",
            segments=(),
            operations=frozenset({GrantOperation.INGEST}),
            read_clearance=internal,
            write_classifications=frozenset({internal}),
            delegable_operations=None,
            expires_at=until,
        ),
    )
    kept, revoked = (call("create_grant", grant).grant_id for _ in range(2))
    issue = IssueCredential("second", worker.principal_id, until)
    held, ended = (call("issue_credential", issue).credential_id for _ in range(2))
    call("revoke_credential", RevokeCredential("second", ended, "rotated"))
    spare = call("issue_credential", issue).credential_id
    call("revoke_credential", RevokeCredential("second", spare, "unused"))
    call("revoke_grant", RevokeGrant("second", revoked, "over"))
    _verified(catalogue, config)
    return config, {
        "create-principal": ("principals", "principal_id", idle.principal_id),
        "issue-credential": ("credentials", "credential_id", held),
        "revoke-credential": ("credential_revocations", "credential_id", ended),
        "create-grant": ("grants", "grant_id", kept),
        "revoke-grant": ("grant_revocations", "grant_id", revoked),
        "realm-bootstrap": ("grants", "grant_id", boot.grant_ids[0]),
        "realm-recover": ("grants", "grant_id", regained.grant_id),
        "other-principal": ("principals", "principal_id", unused.principal_id),
        "other-credential": ("credentials", "credential_id", spare),
        "used": ("credentials", "credential_id", boot.credential_id),
        "never-used": ("credentials", "credential_id", regained.credential_id),
    }


@pytest.mark.parametrize(
    "action",
    [
        "create-principal",
        "issue-credential",
        "revoke-credential",
        "create-grant",
        "revoke-grant",
        "realm-bootstrap",
        "realm-recover",
        "used",
    ],
)
def test_a_row_of_an_administration_command_that_is_gone_is_missed(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
    action: str,
) -> None:
    """A revocation that is gone would restore what it revoked."""
    config, rows = administered
    table, column, identity = rows[action]
    _deleted(catalogue, config, f"{table} WHERE {column} = '{identity}'")
    assert _finding(catalogue, config).code == "authority_row_missing"


def test_a_credential_that_nothing_names_is_not_missed(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
) -> None:
    """A control, and the documented limit: a recovery's credential before its
    first use."""
    config, rows = administered
    table, column, identity = rows["never-used"]
    _deleted(catalogue, config, f"{table} WHERE {column} = '{identity}'")
    _verified(catalogue, config)


@pytest.mark.parametrize("outcome", [Outcome.ALLOW, Outcome.DENY])
def test_a_credential_that_only_a_read_or_a_refusal_names_has_to_exist(
    catalogue: Catalogue, written: CairnConfig, outcome: Outcome
) -> None:
    """Of these events nothing else is kept for a later check."""
    note = replace(_note(), outcome=outcome)
    known = replace(note, credential_verifier_id=_CUSTODY_CREDENTIAL_ID)
    _append(catalogue, written, note, known)
    _verified(catalogue, written)
    _append(catalogue, written, replace(note, credential_verifier_id=uuid4()))
    assert _finding(catalogue, written).code == "authority_row_missing"


def test_a_refused_login_names_no_credential(
    catalogue: Catalogue, written: CairnConfig
) -> None:
    """A control: a token that is malformed, of an unknown credential, or of a
    known one with another secret leaves an honest event."""
    store = catalogue.store(written.paths.data.name)
    now = NOW + timedelta(seconds=25)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: now, uuid_factory=uuid4
    )
    authenticator = CredentialAuthenticator(store, clock=lambda: now)
    unknown, known = (
        mint_token(identity, secrets.token_bytes).text
        for identity in (uuid4(), _CUSTODY_CREDENTIAL_ID)
    )
    for token in ("no token", unknown, known):
        refused = authenticate_request(
            Headers({"authorization": f"Bearer {token}"}),
            authenticator=authenticator,
            transactions=transactions,
            store=store,
            action_code="recall",
            action_kind=ActionKind.DATA,
            correlation_id=uuid4(),
        )
        assert isinstance(refused, Rejected)
    with catalogue.tamper(written.paths.data.name, "ordinary") as connection:
        rows = connection.execute(
            "SELECT canonical_event FROM audit_events WHERE action_code = 'recall'"
        ).fetchall()
    drafts = [parse_canonical_audit_bytes(raw).draft for (raw,) in rows]
    assert {draft.reason_code for draft in drafts} >= {
        "malformed_token",
        "unknown_credential",
        "verifier_mismatch",
    }
    _verified(catalogue, written)


@pytest.mark.parametrize(
    "action", ["create-principal", "issue-credential", "revoke-credential"]
)
def test_a_second_stored_result_that_names_the_same_row_is_refused(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
    action: str,
) -> None:
    """It would hide the row that it named before, which is gone."""
    config, rows = administered
    table, column, lost = rows[action]
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        stored = connection.execute(
            "SELECT mutation_id, result_bytes FROM idempotency_records "
            "WHERE operation = ?",
            (action,),
        ).fetchall()
    named = {json.loads(raw)["result"][column]: (own, raw) for own, raw in stored}
    other = "principal" if action == "create-principal" else "credential"
    kept = rows[f"other-{other}"][2]
    own, raw = named[str(lost)]
    edited = raw.replace(str(lost).encode(), str(kept).encode())
    change = (
        "UPDATE idempotency_records SET result_bytes = ?, result_digest = ? "
        "WHERE mutation_id = ?"
    )
    step = (change, (edited, hashlib.sha256(edited).digest(), own))
    _tamper(catalogue, config, "data", (step,))
    _deleted(catalogue, config, f"{table} WHERE {column} = '{lost}'")
    assert _finding(catalogue, config).code == "idempotency_invalid"


def test_an_administration_event_without_its_stored_result_is_refused(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
) -> None:
    """And a second event of its mutation, and its result under another
    operation: without its result a retry would run the command again."""
    config, rows = administered
    draft = _own_commit(catalogue, config, "create-grant")
    relabel = "UPDATE idempotency_records SET operation = '{}' WHERE mutation_id = '{}'"
    _damaged_by(catalogue, config, relabel.format("create-grants", draft.mutation_id))
    assert _finding(catalogue, config).code == "idempotency_invalid"
    _damaged_by(catalogue, config, relabel.format("create-grant", draft.mutation_id))
    _verified(catalogue, config)
    _append(catalogue, config, draft)
    assert _finding(catalogue, config).code == "idempotency_invalid"


@pytest.mark.parametrize(
    "action",
    [
        "create-principal",
        "issue-credential",
        "revoke-credential",
        "create-grant",
        "revoke-grant",
    ],
)
def test_a_stored_result_of_an_administration_command_that_is_gone_is_missed(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
    action: str,
) -> None:
    config, _ = administered
    own = _own_commit(catalogue, config, action).mutation_id
    _deleted(catalogue, config, f"idempotency_records WHERE mutation_id = '{own}'")
    assert _finding(catalogue, config).code == "idempotency_invalid"


def test_an_event_that_commits_a_mutation_and_replays_another_is_refused(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has its own stored result, and the mutation that it replays never
    was. A replay inserts nothing, so the row of this one could be gone."""
    config, _ = administered
    draft = _own_commit(catalogue, config, "create-principal")
    assert draft.principal_id is not None and draft.credential_verifier_id is not None
    real = CatalogueTransactions._record_mutation

    def both(self: Any, connection: Any, record: Any) -> Any:
        named = replace(record.draft, replay_of_mutation_id=uuid4())
        return real(self, connection, replace(record, draft=named))

    monkeypatch.setattr(CatalogueTransactions, "_record_mutation", both)
    made = _administration(
        catalogue, "admin", lambda: NOW + timedelta(seconds=25)
    ).create_principal(
        Actor(draft.principal_id, draft.credential_verifier_id),
        CreatePrincipal("second", PrincipalKind.WORKLOAD, "both"),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    assert isinstance(made, Committed)
    assert _finding(catalogue, config).code == "idempotency_invalid"


def test_only_a_grant_made_or_revoked_keeps_its_event_for_the_later_checks() -> None:
    """A refusal names no row, and a catalogue may hold any number of them."""
    for action in ("create-grant", "revoke-grant", "realm-bootstrap", "realm-recover"):
        made = replace(_note(action), outcome=Outcome.ALLOW)
        assert verification._judged_later(made)
        assert not verification._judged_later(replace(made, outcome=Outcome.DENY))


@pytest.mark.parametrize("action", ["create-grant", "revoke-grant"])
def test_a_grant_event_without_a_mutation_needs_its_row(
    catalogue: Catalogue,
    administered: tuple[CairnConfig, dict[str, tuple[str, str, UUID]]],
    action: str,
) -> None:
    """No release writes one, but nothing else would find it: a grant that was
    never made, and the revocation of one that is still live."""
    config, rows = administered
    named = uuid4() if action == "create-grant" else rows["create-grant"][2]
    unnamed = replace(
        _own_commit(catalogue, config, action),
        affected_grant_ids=(named,),
        mutation_id=None,
        idempotency_key=None,
        command_digest=None,
    )
    _append(catalogue, config, unnamed)
    assert _finding(catalogue, config).code == "authority_row_missing"


@pytest.mark.parametrize("action", _COMMITTED_ONCE)
def test_a_copied_event_under_a_mutation_that_never_was_is_refused(
    catalogue: Catalogue, written: CairnConfig, action: str
) -> None:
    """Correctly chained, and equal but for the mutation it names. The copy of
    a digest fits no other mutation: that case is a control."""
    draft = _own_commit(catalogue, written, action)
    _append(catalogue, written, replace(draft, mutation_id=uuid4()))
    code = {
        "invalidate": "custody_binding_mismatch"
        if draft.custody_digest is not None
        else "idempotency_invalid"
    }.get(action, "memory_audit_invalid")
    assert _finding(catalogue, written).code == code


@pytest.mark.parametrize("action", _COMMITTED_ONCE)
def test_a_replay_of_a_mutation_that_never_was_is_refused(
    catalogue: Catalogue, written: CairnConfig, action: str
) -> None:
    draft = _own_commit(catalogue, written, action)
    replay = replace(
        draft,
        reason_code="idempotent_replay",
        mutation_id=None,
        replay_of_mutation_id=uuid4(),
        custody_digest=None,
    )
    _append(catalogue, written, replay)
    assert _finding(catalogue, written).code == "idempotency_invalid"


@pytest.mark.parametrize("operation", ["ingest", "invalidate"])
def test_a_stored_result_under_another_operation_is_refused(
    catalogue: Catalogue, written: CairnConfig, operation: str
) -> None:
    """A retry with its key would not find it. The digest covers a bound
    write's result: those cases are controls."""
    draft = _own_commit(catalogue, written, operation)
    change = "UPDATE idempotency_records SET operation = ? WHERE mutation_id = ?"
    step = (change, (f"{operation}-once", str(draft.mutation_id)))
    _tamper(catalogue, written, "data", (step,))
    assert _finding(catalogue, written).code == (
        "idempotency_invalid"
        if draft.custody_digest is None
        else "custody_binding_mismatch"
    )
