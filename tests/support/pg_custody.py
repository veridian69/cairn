"""A PostgreSQL catalogue holding exact evidence, for the Attic's tests
(slice 5: ``tests/evidence/test_pg_attic.py``, ``test_pg_delivery.py``), the
leakage probes' readers of the server log and the application's logging,
and ``Double``, the Attic double delivery's tests share on both backends
(``test_delivery.py`` too).

Fixture rows are legal writes of ``cairn_app`` (``catalogue.tamper``'s
``ordinary``). Never imported by ``src/``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import string
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from cairn.catalogue.transactions import CatalogueTransactions
from cairn.evidence.pg_attic import PostgresAttic
from support.catalogue_fixture import Catalogue
from support.pg_statements import Sites, logged_site, read_statement_log
from support.postgres import Unavailable, find_docker

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
AT = "2026-11-29T12:00:00.000000Z"
REALM = "local"
PRINCIPAL = "21111111-1111-4111-8111-111111111111"
ASSERTION = "31111111-1111-4111-8111-111111111111"
EXACT = UUID("41111111-1111-4111-8111-111111111111")
EXTERNAL = UUID("42222222-2222-4222-8222-222222222222")
UNRECORDED = UUID("43333333-3333-4333-8333-333333333333")
PAYLOAD = b"exact evidence \xff\xfe not UTF-8"
OTHER = b"other evidence of the same length!"[: len(PAYLOAD)]

_RECORD = (
    "INSERT INTO evidence_records (evidence_id, realm_id, scope_segments, "
    "classification, payload_digest, assertion_id, payload_length, "
    "external_uri, recorded_at) VALUES (?, ?, '[]', 'internal', ?, ?, ?, ?, ?)"
)


def digest(payload: bytes) -> bytes:
    return hashlib.sha256(payload).digest()


# ``Double``'s answer when it has none of its own: the real adapter's.
UNSET = object()


class Double:
    """A real Attic with a ``before`` hook, an optional answer in place of
    the real one, and the real write skipped when ``write`` is false. On
    PostgreSQL the real Attic is ``PostgresAttic`` and delivery calls
    ``store_in``, whose hook runs inside the row's transaction (``tx``); on
    SQLite it is ``SqliteAttic`` and delivery calls ``store()``, which runs
    in no catalogue transaction, so the hook is given ``None``. Keeps, in
    order, the identity and the bytes of each call and what the real write
    answered.

    A call delivery must not make on the backend fails at the double,
    before any hook runs or answer is given: ``store()`` of a double of
    ``PostgresAttic``, ``store_in`` of any other, and ``fetch`` or
    ``search`` unless the test asked for reads (``reads=True``)."""

    def __init__(
        self,
        real: Any,
        *,
        before: Callable[[Any, int], None] | None = None,
        answer: object = UNSET,
        write: bool = True,
        reads: bool = False,
    ) -> None:
        self.real = real
        self.before = before
        self.answer = answer
        self.write = write
        self.reads = reads
        self.calls = 0
        self.received: list[UUID] = []
        self.payloads: list[bytes] = []
        self.results: list[Any] = []

    def store(self, evidence_id: UUID, payload: bytes) -> Any:
        if isinstance(self.real, PostgresAttic):
            raise AssertionError("delivery on PostgreSQL never calls store()")
        return self._call(
            None, evidence_id, payload, lambda: self.real.store(evidence_id, payload)
        )

    def fetch(self, evidence_id: UUID) -> Any:
        if not self.reads:
            raise AssertionError("delivery never fetches")
        return self.real.fetch(evidence_id)

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        if not self.reads:
            raise AssertionError("delivery never searches")
        return self.real.search(query, limit)  # type: ignore[no-any-return]

    def store_in(
        self, tx: Any, evidence_id: UUID, payload: bytes, digest: bytes
    ) -> Any:
        if not isinstance(self.real, PostgresAttic):
            raise AssertionError("only delivery on PostgreSQL calls store_in")
        return self._call(
            tx,
            evidence_id,
            payload,
            lambda: self.real.store_in(tx, evidence_id, payload, digest),
        )

    def _call(
        self, tx: Any, evidence_id: UUID, payload: bytes, write: Callable[[], Any]
    ) -> Any:
        self.calls += 1
        self.received.append(evidence_id)
        self.payloads.append(payload)
        if self.before is not None:
            self.before(tx, self.calls)
        result = write() if self.write else None
        if self.write:
            self.results.append(result)
        return result if self.answer is UNSET else self.answer


@dataclass
class World:
    catalogue: Catalogue
    attic: PostgresAttic
    transactions: CatalogueTransactions

    def rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
        with self.catalogue.tamper("main") as connection:
            return list(connection.execute(sql, parameters).fetchall())

    def payloads(self) -> list[tuple[str, bytes, bytes]]:
        return self.rows(
            "SELECT evidence_id, payload, digest FROM attic_payloads ORDER BY id"
        )

    def outbox(self) -> list[tuple[str, bytes]]:
        return self.rows(
            "SELECT work_id, payload FROM evidence_outbox ORDER BY work_id"
        )

    def enqueue(
        self,
        work: int,
        payload: bytes,
        evidence_id: UUID = EXACT,
        created_at: str = AT,
    ) -> str:
        work_id = f"5{work:07x}-1111-4111-8111-111111111111"
        with self.catalogue.tamper("main") as connection:
            connection.execute(
                "INSERT INTO evidence_outbox (work_id, kind, evidence_id, "
                "mutation_id, payload, created_at, attempts) "
                "VALUES (?, 'store-payload', ?, ?, ?, ?, 0)",
                (work_id, str(evidence_id), work_id, payload, created_at),
            )
        return work_id

    def add_record(self, evidence_id: UUID, payload: bytes) -> None:
        """Another exact record, of the world's assertion, for ``payload``."""
        with self.catalogue.tamper("main") as connection:
            connection.execute(
                _RECORD,
                (
                    str(evidence_id),
                    REALM,
                    digest(payload),
                    ASSERTION,
                    len(payload),
                    None,
                    AT,
                ),
            )

    def entries(self) -> list[tuple[str, bytes, int, str | None, str | None]]:
        """Every outbox entry: work id, bytes, attempts, the last attempt's
        time and failure code."""
        return self.rows(
            "SELECT work_id, payload, attempts, last_attempt_at, last_failure_code "
            "FROM evidence_outbox ORDER BY work_id"
        )

    def retried(self, work_id: str, attempts: int, at: str, code: str) -> None:
        """An earlier retry record of the entry, as delivery writes one."""
        with self.catalogue.tamper("main") as connection:
            connection.execute(
                "UPDATE evidence_outbox SET attempts = ?, last_attempt_at = ?, "
                "last_failure_code = ? WHERE work_id = ?",
                (attempts, at, code, work_id),
            )

    def insert_payload(self, payload: bytes, digest: bytes) -> None:
        """A payload row ``cairn_app`` may legally insert, whatever its
        bytes and digest: nothing in the schema relates them."""
        with self.catalogue.tamper("main") as connection:
            connection.execute(
                "INSERT INTO attic_payloads (evidence_id, payload, digest) "
                "VALUES (?, ?, ?)",
                (str(EXACT), payload, digest),
            )


def world_for(
    catalogue: Catalogue,
    payload: bytes = PAYLOAD,
    *extra: str,
    length: int | None = None,
    site: str = "tests/support/pg_custody.py",
) -> World:
    """A catalogue with an exact record for ``payload`` (``EXACT``), whose
    length is ``length`` when given, and an external-custody one
    (``EXTERNAL``), and no outbox entry."""
    if extra:
        catalogue.extend(list(extra), site)
    catalogue.create("main", INSTANCE_ID, NOW)
    with catalogue.tamper("main") as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", (REALM, AT)
        )
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, 'workload', 'agent', ?)",
            (PRINCIPAL, AT),
        )
        connection.execute(
            "INSERT INTO assertions (assertion_id, realm_id, scope_segments, "
            "classification, source_type, principal_id, observed_at, metadata, "
            "recorded_at) VALUES (?, ?, '[]', 'internal', 'agent-claim', ?, "
            "NULL, NULL, ?)",
            (ASSERTION, REALM, PRINCIPAL, AT),
        )
        record = _RECORD
        connection.execute(
            record,
            (
                str(EXACT),
                REALM,
                digest(payload),
                ASSERTION,
                len(payload) if length is None else length,
                None,
                AT,
            ),
        )
        connection.execute(
            record,
            (
                str(EXTERNAL),
                REALM,
                digest(payload),
                None,
                None,
                "https://example.test/evidence",
                AT,
            ),
        )
    store = catalogue.store("main")
    transactions = CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: INSTANCE_ID,
    )
    return World(catalogue, PostgresAttic(transactions), transactions)


def server_log(catalogue: Catalogue) -> str | None:
    """The fixture's container log, as the spike read it (section F), or
    None if it could not be read. Every xdist worker shares the container:
    lines of other tests are in it too, and none of them can carry this
    test's random canary."""
    docker = find_docker()
    if isinstance(docker, Unavailable):
        return None
    read = docker.run("logs", catalogue.server.address.name)
    if read.returncode != 0:
        return None
    return str(read.stdout) + str(read.stderr)


def canary_in(text: str, canary: str) -> bool:
    lowered = text.lower()
    return canary.lower() in lowered or canary.encode().hex() in lowered


@contextmanager
def private_logging() -> Iterator[list[str]]:
    """Every record that reaches the root logger while the block runs,
    formatted as a standard handler would format it (exception text
    included), in a list of the caller's own. The root's other handlers are
    set aside meanwhile, pytest's among them, so that a record carrying a
    payload reaches no captured-log section of a failure report.

    Limit: a logger that does not propagate never reaches the root, so its
    records are not seen here; its output is seen only if it goes to
    stdout or stderr, which the probe reads."""
    root = logging.getLogger()
    records: list[str] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    handlers, level = root.handlers[:], root.level
    root.handlers[:] = [_Keep(level=logging.DEBUG)]
    root.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


def canary_probe(
    catalogue: Catalogue,
    directory: Path,
    capfd: Any,
    act: Callable[[World, bytes], list[str]],
    sites: set[str],
) -> list[str]:
    """Runs ``act`` on a world whose exact record is a canary payload, and
    looks for the canary in every diagnostic (``diagnostics_probe``), the
    fixture's stores writing the statement log under ``directory``."""
    catalogue.statement_log = directory / "statements"
    catalogue.statement_log.mkdir()
    return diagnostics_probe(
        catalogue,
        capfd,
        lambda payload: act(world_for(catalogue, payload), payload),
        sites,
        catalogue.statement_log,
    )


def diagnostics_probe(
    catalogue: Catalogue,
    capfd: Any,
    act: Callable[[bytes], list[str]],
    sites: set[str],
    statement_log: Path,
) -> list[str]:
    """Runs ``act`` with a canary payload, ASCII and so valid UTF-8, and
    looks for the canary in every diagnostic: the records that reach the
    root logger, the process's stdout and stderr descriptors, captured by
    ``capfd`` (where the runtime's own log goes), the
    server log's delta, and the statement log in ``statement_log``, which
    must also show that ``sites`` ran. The server log's positive control
    is a refused statement on the fixture's catalogue ``main``, which must
    exist and be free when ``act`` returns. ``act`` returns its own closed
    codes. Returns the closed codes of what went wrong, in the order found;
    an empty list is a pass. Everything runs behind one reporting boundary:
    the raw values stay in this frame, whatever is raised is caught, the
    captured streams are drained on every exit, and only codes leave.

    Limit: the canary is a random synthetic token, so a failure that printed
    it would disclose nothing real (owner's ruling, 29 November 2026). The
    server log's DETAIL of a CHECK violation, which prints the failing row
    is accepted by the owner's ruling of the same day and is
    not probed here."""
    codes: list[str] = []
    # Letters only, so that text search's simple parser keeps it one token:
    # a hyphen with an all-decimal suffix is split, and the vector of a
    # correctly stored canary would then not hold it whole.
    canary = "canary" + "".join(
        secrets.choice(string.ascii_lowercase) for _ in range(16)
    )
    control = f"control-{secrets.token_hex(8)}"
    out_control = f"stdout-control-{secrets.token_hex(8)}"
    err_control = f"stderr-control-{secrets.token_hex(8)}"
    payload = (canary + " evidence ").encode() * 64
    try:
        before = server_log(catalogue)
        if before is None:
            codes.append("server_log_unreadable")
            return codes

        with private_logging() as records:
            codes.extend(act(payload))
            # The sink's own positive control: a record whose only mention
            # of the marker is its exception text must be seen.
            try:
                raise RuntimeError(control)
            except RuntimeError:
                logging.getLogger("leak-control").exception("control")
            # Each stream's own positive control, written to its descriptor
            # and read when the captures are drained.
            os.write(1, f"{out_control}\n".encode())
            os.write(2, f"{err_control}\n".encode())
        logged_text = "\n".join(records)
        if not canary_in(logged_text, control):
            codes.append("logging_control_missing")

        # The server log's positive control: a harmless refused statement,
        # on a session of the application role, whose error the server must
        # log with that session's process identifier in the line prefix.
        marker = f"leak_control_{secrets.token_hex(6)}"
        held: list[Any] = []
        refused = False
        try:
            with catalogue.tamper("main") as connection:
                held.extend(
                    connection.execute(
                        "SELECT current_setting('log_error_verbosity'), "
                        "pg_backend_pid()"
                    ).fetchone()
                )
                connection.execute(f"SELECT 1 / 0 AS {marker}")
        except psycopg.Error:
            refused = True
        if not refused or len(held) != 2:
            codes.append("server_control_not_refused")
            return codes
        verbosity, pid = held
        # The setting is a superuser's (PGC_SUSET) and the store sets it in
        # no transaction, so every cairn_app session of the database has it.
        if verbosity != "default":
            codes.append("log_error_verbosity_not_default")
        added = ""
        for _ in range(50):
            now = server_log(catalogue)
            if now is None or not now.startswith(before):
                codes.append("server_log_did_not_extend")
                return codes
            added = now[len(before) :]
            if marker in added:
                break
            time.sleep(0.1)
        lines = [line for line in added.splitlines() if marker in line]
        if not lines:
            codes.append("server_control_not_logged")
        elif not all(f"[{pid}]" in line for line in lines):
            codes.append("server_control_without_its_pid")
        if canary_in(added, canary):
            codes.append("canary_in_server_log")

        resolver = Sites()
        ran = {
            logged_site(record["frames"], resolver)
            for record in read_statement_log(statement_log)
        }
        if not sites <= ran:
            codes.append("site_not_logged")
        logged_statements = "".join(
            path.read_text(encoding="utf-8")
            for path in sorted(statement_log.glob("pg-statements-*.jsonl"))
        )
        if canary_in(logged_statements, canary):
            codes.append("canary_in_statement_log")
        if canary_in(logged_text, canary):
            codes.append("canary_in_application_logging")
    except Exception as error:  # noqa: BLE001 - the boundary: its type only
        codes.append(f"probe_raised_{type(error).__name__}")
    finally:
        # Read on every exit, which empties pytest's capture of the two
        # streams: nothing written during the probe reaches a report.
        captured = capfd.readouterr()
        if canary_in(captured.out + captured.err, canary):
            codes.append("canary_in_stdout_or_stderr")
        if not canary_in(captured.out, out_control):
            codes.append("stdout_control_missing")
        if not canary_in(captured.err, err_control):
            codes.append("stderr_control_missing")
    return codes
