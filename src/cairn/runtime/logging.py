import json
import logging
import math
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TextIO
from uuid import UUID

from cairn.runtime.lease import shown_detail

_EXCEPTION_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
# An adapter error's safe ``code`` identifier (I-32): lower-case snake,
# bounded, nothing that could carry content.
_ADAPTER_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")
# A realm identifier, as ``cairn.catalogue.audit`` constrains it.
_REALM = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_STACK_BASENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.]{0,127}\Z")
# Bounds an outbox row's raw work_id exactly as tightly as migration 0003's
# CHECK does — length 36, hex digits and dashes only — without asserting it
# parses as a real UUID. It may not: the CHECK pins that shape but not that
# every wildcard-matched position is a hex digit rather than another dash,
# so a schema-legal row can still fail UUID() construction (see
# cairn.evidence.delivery._parse_batch). Logging the raw string is what lets
# an operator find the row by primary key without this module trying to
# round-trip a value it cannot trust as a real identity.
_OUTBOX_WORK_ID = re.compile(r"[0-9a-f-]{36}\Z")


def is_safe_outbox_identity(value: str) -> bool:
    """Whether ``value`` is safe to pass as ``SafeLogger.emit``'s
    ``work_id``. Exposed so a caller holding a raw, not-yet-trusted
    identity (e.g. ``cairn.evidence.delivery._parse_batch``, reading a row
    whose shape CHECK a restored-from-pre-STRICT catalogue might not
    actually satisfy) can decide *before* calling ``emit`` whether it holds
    a safe value — the guard must not depend on ``emit``'s own validation
    being the last line of defence, since raising there is exactly the
    crash this exists to prevent."""
    return type(value) is str and _OUTBOX_WORK_ID.fullmatch(value) is not None


# Slice 7, S5 restated (2 December 2026): one sample per query vector a
# request asks ``PostgresIndex`` for, the monotonic time in milliseconds
# until it has the vector or gives up. It includes the wait for one of the
# places for query embeddings, so a long sample can be a busy server as well
# as a slow provider, and a near-zero one a refusal at once, without a call.
# A wait for a place that ``close()`` ends leaves no sample.
# The foundation middleware sets a fresh list per request
# and logs the sum on ``request_completed``: present, 0.0 included, whenever
# the request asked for a vector; absent otherwise (semantic off, a
# refusal before the index step, or one of the index
# refusals ``PostgresIndex._query_vector`` lists). A list, not a value: the
# authority runs in an ``anyio.to_thread`` worker on a copy of the
# request's context, which a set would not leave but an append does. Both
# MCP mounts are stateless, so each HTTP request starts its own server
# task in this context; a stateful mount would attribute waits to the
# request that opened the session, so revisit this if one is ever added.
# Unset outside a request (the CLI, offline tools), so nothing is recorded.
QUERY_EMBEDDING_WAITS: ContextVar[list[float] | None] = ContextVar(
    "cairn_query_embedding_waits", default=None
)


def record_query_embedding_wait(milliseconds: float) -> None:
    """The only writer: a value the logger would refuse raises here, in
    the request, rather than at the log call after the response."""
    safe = _validate_optional_duration(milliseconds, "query_embedding_wait_ms")
    if safe is None:
        raise TypeError("query_embedding_wait_ms must be a number")
    waits = QUERY_EMBEDDING_WAITS.get()
    if waits is not None:
        waits.append(safe)


class LogEvent(StrEnum):
    # A start wrote a realm's custody checkpoint, one line for each realm.
    CUSTODY_CHECKPOINT_WRITTEN = "custody_checkpoint_written"
    CATALOGUE_VERIFIED = "catalogue_verified"
    RUNTIME_START_FAILED = "runtime_start_failed"
    RUNTIME_STARTED = "runtime_started"
    RUNTIME_STOPPED = "runtime_stopped"
    # Plan slice 4, PR D: the server's PostgreSQL lease failed its
    # heartbeat, and a failure to release the store at shutdown.
    LEASE_LOST = "lease_lost"
    STORE_RELEASE_FAILED = "store_release_failed"
    REQUEST_COMPLETED = "request_completed"
    EVIDENCE_DELIVERY_COMPLETED = "evidence_delivery_completed"
    EVIDENCE_DIGEST_MISMATCH = "evidence_digest_mismatch"
    EVIDENCE_RECORD_UNREADABLE = "evidence_record_unreadable"
    EVIDENCE_OUTBOX_ROW_UNREADABLE = "evidence_outbox_row_unreadable"
    EVIDENCE_FETCH_FAILED = "evidence_fetch_failed"
    EVIDENCE_OUTBOX_AGE_UNREADABLE = "evidence_outbox_age_unreadable"
    EVIDENCE_DELIVERY_FAILED = "evidence_delivery_failed"
    # Slice 5, design note 5: a payload the search repair left without a
    # search row (decision 10), and a repair pass that raised.
    EVIDENCE_SEARCH_NOT_INDEXED = "evidence_search_not_indexed"
    EVIDENCE_SEARCH_REPAIR_FAILED = "evidence_search_repair_failed"
    PROJECTION_DELIVERY_COMPLETED = "projection_delivery_completed"
    PROJECTION_OUTBOX_ROW_UNREADABLE = "projection_outbox_row_unreadable"
    PROJECTION_OUTBOX_AGE_UNREADABLE = "projection_outbox_age_unreadable"
    PROJECTION_DELIVERY_FAILED = "projection_delivery_failed"
    STALE_INDEX_CANDIDATE = "stale_index_candidate"
    # Retrieve on PostgreSQL answered without search by meaning
    # because the query could not be embedded.
    RETRIEVE_SEMANTIC_DEGRADED = "retrieve_semantic_degraded"
    # A store or index failure ended a retrieve and its denial could not be
    # recorded, or the outcome of recording it is unknown: ``exception_type``
    # is the audit write's failure, by class name alone.
    RETRIEVE_DENIAL_UNRECORDED = "retrieve_denial_unrecorded"
    RECALL_SEMANTIC_DEGRADED = "recall_semantic_degraded"
    # A recall, a page of one or a retrieve left out a fact that its caller
    # may read, because the stored body is not valid UTF-8. ``cairn verify``
    # names such facts; the line does not.
    FACT_BODY_UNREADABLE = "fact_body_unreadable"
    # A page of proposal-list left out a proposal that its caller may read,
    # because its reason or its rejection's is not valid UTF-8. The line
    # names the proposal in ``proposal_id``.
    PROPOSAL_REASON_UNREADABLE = "proposal_reason_unreadable"
    # A recall, a page of one or a history left out a disagreement or a
    # resolution that its caller may read, for the same damage to its reason.
    # The line names it in ``relationship_id``.
    RELATIONSHIP_REASON_UNREADABLE = "relationship_reason_unreadable"
    SEMANTIC_INDEX_REFUSED = "semantic_index_refused"
    SEMANTIC_INDEX_RETRYING = "semantic_index_retrying"
    SEMANTIC_INDEX_RECOVERED = "semantic_index_recovered"
    # The embedding drift check (configured compatible provider): references
    # taken at start, a confirmed drift, drift recorded earlier that a start
    # found still holding (until rebuild-index), a drift row (pending or
    # confirmed) the store refused to keep (retried), a mismatch the next
    # round did not repeat, a mismatch whose confirming round went
    # unanswered (kept and checked again soon), and a check the provider
    # could not answer.
    EMBEDDING_REFERENCES_TAKEN = "embedding_references_taken"
    EMBEDDING_DRIFT_DETECTED = "embedding_drift_detected"
    EMBEDDING_DRIFT_HELD = "embedding_drift_held"
    EMBEDDING_DRIFT_UNSAVED = "embedding_drift_unsaved"
    EMBEDDING_DRIFT_UNCONFIRMED = "embedding_drift_unconfirmed"
    EMBEDDING_DRIFT_SUSPECTED = "embedding_drift_suspected"
    EMBEDDING_DRIFT_CHECK_FAILED = "embedding_drift_check_failed"
    PROJECTION_REPAIR_ENQUEUED = "projection_repair_enqueued"
    PROJECTION_REPAIR_OVER_CAP = "projection_repair_over_cap"
    PROJECTION_REPAIR_UNREPAIRABLE = "projection_repair_unrepairable"
    PROJECTION_REPAIR_FAILED = "projection_repair_failed"
    # At start, a store TLS certificate (the CA in ``sslrootcert`` or the
    # server's) inside its expiry warning, and one that could not be read.
    STORE_CERTIFICATE_EXPIRING = "store_certificate_expiring"
    STORE_CERTIFICATE_UNCHECKED = "store_certificate_unchecked"
    # The nightly report of what could be tidied (runtime/dreaming.py).
    DREAMING_REPORT_COMPLETED = "dreaming_report_completed"
    DREAMING_REPORT_FAILED = "dreaming_report_failed"
    # Statements for new long facts (runtime/dreaming_statements.py).
    DREAMING_STATEMENTS_COMPLETED = "dreaming_statements_completed"
    DREAMING_STATEMENTS_FAILED = "dreaming_statements_failed"


class Operation(StrEnum):
    CATALOGUE_MIGRATE = "catalogue_migrate"
    CATALOGUE_VERIFY = "catalogue_verify"
    HEALTH_LIVE = "health_live"
    HEALTH_STARTUP = "health_startup"
    HEALTH_READY = "health_ready"
    METRICS = "metrics"
    # One member per I-70 ``/v1`` route (P-32), so the foundation
    # middleware's safe request logging and metrics label every operation.
    # Added together in Task 6; Tasks 7-9 register the remaining routes
    # against the members already named here.
    INGEST = "ingest"
    PROMOTE = "promote"
    INVALIDATE = "invalidate"
    READ_EVIDENCE = "read_evidence"
    RETRIEVE = "retrieve"
    CREATE_PRINCIPAL = "create_principal"
    ISSUE_CREDENTIAL = "issue_credential"
    REVOKE_CREDENTIAL = "revoke_credential"
    CREATE_GRANT = "create_grant"
    REVOKE_GRANT = "revoke_grant"
    READ_AUDIT_EVENTS = "read_audit_events"
    INSTANCE = "instance"
    MEMORY_DIAGNOSE = "memory_diagnose"
    MEMORY_REMEMBER = "memory_remember"
    MEMORY_RECALL = "memory_recall"
    MEMORY_HISTORY = "memory_history"
    MEMORY_RECALL_PAGE = "memory_recall_page"
    MEMORY_EVIDENCE_WINDOW = "memory_evidence_window"
    MEMORY_SUGGEST = "memory_suggest"
    MEMORY_PROPOSE = "memory_propose"
    MEMORY_PROPOSAL_LIST = "memory_proposal_list"
    MEMORY_PROPOSAL_READ = "memory_proposal_read"
    MEMORY_PROPOSAL_ACCEPT = "memory_proposal_accept"
    MEMORY_PROPOSAL_REJECT = "memory_proposal_reject"
    MEMORY_DISAGREE = "memory_disagree"
    MEMORY_RESOLVE = "memory_resolve"
    MEMORY_CORRECT = "memory_correct"
    MEMORY_SESSION_OPEN = "memory_session_open"
    MEMORY_TURN_BEGIN = "memory_turn_begin"
    MEMORY_TURN_PREPARE = "memory_turn_prepare"
    MEMORY_TURN_COMMIT = "memory_turn_commit"
    MEMORY_TURN_ABANDON = "memory_turn_abandon"
    MEMORY_SESSION_READ = "memory_session_read"
    MEMORY_VISIT_ISSUE = "memory_visit_issue"
    MEMORY_VISIT_ACKNOWLEDGE = "memory_visit_acknowledge"


class Transport(StrEnum):
    """Which surface served a request (I-84's one new dimension, P-57).

    Low-cardinality by construction — the closed set of transports Cairn
    publishes, never a caller-supplied string. The ``Operation`` above says
    *what* was asked; this says *through which surface*, because slice 7
    mounts a second one over the same eleven operations and a metric that
    could not tell them apart would make an MCP regression invisible behind
    REST's traffic.

    P-57 pins the argument carrying this as explicit and undefaulted at
    every call site: a default would silently re-label the very thing the
    dimension exists to distinguish.
    """

    REST = "rest"
    MCP = "mcp"


class OutcomeCode(StrEnum):
    """What a request came to. Every refusal of a caller's request is named by
    its stable failure code (I-32, amended 22 December 2026);
    ``client_disconnected`` is a request whose client left while its body was
    read, which gets no answer."""

    SUCCESS = "success"
    INVALID_REQUEST = "invalid_request"
    AUTHENTICATION_FAILED = "authentication_failed"
    AUTHORISATION_DENIED = "authorisation_denied"
    SECRET_REJECTED = "secret_rejected"
    NOT_FOUND = "not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    INSTANCE_MISMATCH = "instance_mismatch"
    CLIENT_DISCONNECTED = "client_disconnected"
    INTERNAL_ERROR = "internal_error"
    UNAVAILABLE = "unavailable"


class Dependency(StrEnum):
    CATALOGUE = "catalogue"


class RuntimeFailureCode(StrEnum):
    ALREADY_LOCKED = "already_locked"
    CATALOGUE_INVALID = "catalogue_invalid"
    CONTRACT_UNAVAILABLE = "contract_unavailable"
    CREDENTIALS_UNAVAILABLE = "credentials_unavailable"
    DATA_UNAVAILABLE = "data_unavailable"
    INSTANCE_MISMATCH = "instance_mismatch"
    # A start-up refusal of the PostgreSQL store. Its closed code, such as
    # store_not_activated, reaches the log in the detail field.
    STORE_INVALID = "store_invalid"


class StoreCertificate(StrEnum):
    """Which certificate of the store's TLS a start-up line is about."""

    CA = "ca"
    SERVER = "server"


_CERTIFICATE_EVENTS = frozenset(
    {LogEvent.STORE_CERTIFICATE_EXPIRING, LogEvent.STORE_CERTIFICATE_UNCHECKED}
)


class QueryEmbeddingCode(StrEnum):
    """Why a query could not be embedded: the closed codes of
    ``PostgresIndex``'s query embedding error. Any other code is reported
    as ``QUERY_EMBEDDING_UNRECOGNISED`` and never verbatim."""

    EMBEDDING_UNAVAILABLE = "embedding_unavailable"
    EMBEDDING_INVALID = "embedding_invalid"
    EMBEDDING_ENVIRONMENT_REFUSED = "embedding_environment_refused"
    EMBEDDING_SDK_INCOMPATIBLE = "embedding_sdk_incompatible"
    EMBEDDING_KEY_REFUSED = "embedding_key_refused"
    EMBEDDING_TLS_REFUSED = "embedding_tls_refused"
    EMBEDDING_INPUT_REFUSED = "embedding_input_refused"
    EMBEDDING_SPACE_REBUILD_REQUIRED = "embedding_space_rebuild_required"
    EMBEDDING_DRIFT = "embedding_drift"
    EMBEDDING_UNSTABLE = "embedding_unstable"
    QUERY_EMBEDDING_BUSY = "query_embedding_busy"
    QUERY_EMBEDDING_UNAVAILABLE = "query_embedding_unavailable"
    VECTOR_INVALID = "vector_invalid"
    QUERY_EMBEDDING_UNRECOGNISED = "query_embedding_unrecognised"


@dataclass(frozen=True, slots=True)
class _LogPayload:
    event: str
    instance_id: str | None
    correlation_id: str | None
    operation: str | None
    transport: str | None
    outcome_code: str | None
    duration_ms: float | None
    query_embedding_wait_ms: float | None
    dependency: str | None
    failure_code: str | None
    detail: str | None
    adapter_code: str | None
    retry_attempt: int | None
    exception_type: str | None
    stack_location: str | None
    delivered: int | None
    failed: int | None
    remaining: int | None
    evidence_id: str | None
    work_id: str | None
    candidate_id: str | None
    proposal_id: str | None
    relationship_id: str | None
    similarity: float | None
    canary: int | None
    drift_state: str | None
    certificate: str | None
    not_after: str | None
    days_left: int | None
    realm: str | None
    covered_writes: int | None
    covered_rows: int | None
    figures: dict[str, int] | None


# The events that may carry ``similarity`` and ``canary``: a cosine of two
# vectors of fixed public texts, and a position among those texts, 0 to 3 on
# the query side and 4 to 7 on the document side (four canaries, two sides;
# a test holds this to ``EMBEDDING_CANARIES``).
_DRIFT_EVENTS = frozenset(
    {
        LogEvent.EMBEDDING_REFERENCES_TAKEN,
        LogEvent.EMBEDDING_DRIFT_DETECTED,
        LogEvent.EMBEDDING_DRIFT_HELD,
        LogEvent.EMBEDDING_DRIFT_UNCONFIRMED,
        LogEvent.EMBEDDING_DRIFT_SUSPECTED,
    }
)
CANARY_POSITIONS = 8


class _SafeJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if not isinstance(record.msg, _LogPayload):
            raise TypeError("safe logger received an invalid payload")
        payload: dict[str, object] = {
            key: value for key, value in asdict(record.msg).items() if value is not None
        }
        payload["time"] = datetime.fromtimestamp(record.created, UTC).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        return json.dumps(payload, sort_keys=True)


_FIGURE_EVENTS = frozenset(
    {
        LogEvent.DREAMING_REPORT_COMPLETED,
        LogEvent.DREAMING_STATEMENTS_COMPLETED,
        LogEvent.DREAMING_STATEMENTS_FAILED,
    }
)


class SafeLogger:
    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger

    def emit(
        self,
        event: LogEvent,
        /,
        *,
        level: int = logging.INFO,
        instance_id: UUID | None = None,
        correlation_id: UUID | None = None,
        operation: Operation | None = None,
        transport: Transport | None,
        outcome_code: OutcomeCode | None = None,
        duration_ms: float | None = None,
        query_embedding_wait_ms: float | None = None,
        dependency: Dependency | None = None,
        failure_code: RuntimeFailureCode | None = None,
        detail: str | None = None,
        adapter_code: str | None = None,
        retry_attempt: int | None = None,
        exception_type: str | None = None,
        stack_location: str | None = None,
        delivered: int | None = None,
        failed: int | None = None,
        remaining: int | None = None,
        evidence_id: UUID | None = None,
        work_id: str | None = None,
        candidate_id: UUID | None = None,
        proposal_id: UUID | None = None,
        relationship_id: UUID | None = None,
        similarity: float | None = None,
        canary: int | None = None,
        drift_state: str | None = None,
        certificate: StoreCertificate | None = None,
        not_after: datetime | None = None,
        days_left: int | None = None,
        realm: str | None = None,
        covered_writes: int | None = None,
        covered_rows: int | None = None,
        figures: dict[str, int] | None = None,
    ) -> None:
        if type(event) is not LogEvent:
            raise TypeError("event must be a LogEvent")
        if type(level) is not int or level < 0:
            raise TypeError("level must be a non-negative integer")
        if instance_id is not None and type(instance_id) is not UUID:
            raise TypeError("instance_id must be a UUID")
        if correlation_id is not None and type(correlation_id) is not UUID:
            raise TypeError("correlation_id must be a UUID")
        if operation is not None and type(operation) is not Operation:
            raise TypeError("operation must be an Operation")
        # Optional here rather than required as it is on ``observe_request``:
        # most events this logger carries are lifecycle or background work
        # that no transport served. P-57's undefaulted rule still holds
        # where it bites — there is no ``rest`` default anywhere, so an
        # omitted transport is absent from the line rather than wrong on it.
        if transport is not None and type(transport) is not Transport:
            raise TypeError("transport must be a Transport")
        if outcome_code is not None and type(outcome_code) is not OutcomeCode:
            raise TypeError("outcome_code must be an OutcomeCode")
        safe_duration_ms = _validate_optional_duration(duration_ms, "duration_ms")
        safe_wait_ms = _validate_optional_duration(
            query_embedding_wait_ms, "query_embedding_wait_ms"
        )
        if safe_wait_ms is not None and event is not LogEvent.REQUEST_COMPLETED:
            raise TypeError("query_embedding_wait_ms is for request_completed only")
        if dependency is not None and type(dependency) is not Dependency:
            raise TypeError("dependency must be a Dependency")
        if failure_code is not None and type(failure_code) is not RuntimeFailureCode:
            raise TypeError("failure_code must be a RuntimeFailureCode")
        if detail is not None and shown_detail(detail) is None:
            # The closed start-up refusal code of a store, and nothing else.
            raise TypeError("detail must be a store start-up refusal code")
        if adapter_code is not None and (
            type(adapter_code) is not str
            or _ADAPTER_CODE.fullmatch(adapter_code) is None
        ):
            raise TypeError("adapter_code must be a safe identifier")
        if retry_attempt is not None and (
            type(retry_attempt) is not int or retry_attempt < 0
        ):
            raise TypeError("retry_attempt must be a non-negative integer")
        if exception_type is not None and (
            type(exception_type) is not str
            or _EXCEPTION_CLASS.fullmatch(exception_type) is None
        ):
            raise TypeError("exception_type must be an exception class name")
        _validate_optional_stack_location(stack_location)
        _validate_optional_count(delivered, "delivered")
        _validate_optional_count(failed, "failed")
        _validate_optional_count(remaining, "remaining")
        if evidence_id is not None and type(evidence_id) is not UUID:
            raise TypeError("evidence_id must be a UUID")
        if work_id is not None and (
            type(work_id) is not str or _OUTBOX_WORK_ID.fullmatch(work_id) is None
        ):
            raise TypeError("work_id must be a 36-character hex/dash identity")
        if candidate_id is not None and type(candidate_id) is not UUID:
            raise TypeError("candidate_id must be a UUID")
        if proposal_id is not None and (
            type(proposal_id) is not UUID
            or event is not LogEvent.PROPOSAL_REASON_UNREADABLE
        ):
            raise TypeError("proposal_id is a UUID, on its event only")
        if relationship_id is not None and (
            type(relationship_id) is not UUID
            or event is not LogEvent.RELATIONSHIP_REASON_UNREADABLE
        ):
            raise TypeError("relationship_id is a UUID, on its event only")
        if canary is not None and (
            type(canary) is not int or not 0 <= canary < CANARY_POSITIONS
        ):
            raise TypeError("canary must be a canary position, 0 to 7")
        if similarity is not None and (
            type(similarity) is not float
            or not math.isfinite(similarity)
            or not -1.0 <= similarity <= 1.0
        ):
            raise TypeError("similarity must be a finite float in [-1, 1]")
        if (similarity is not None or canary is not None) and (
            event not in _DRIFT_EVENTS
        ):
            raise TypeError("similarity and canary are for the drift events only")
        if drift_state is not None and (
            drift_state not in ("pending", "confirmed")
            or event is not LogEvent.EMBEDDING_DRIFT_HELD
        ):
            raise TypeError("drift_state is pending or confirmed, on the held event")
        if certificate is not None and (
            type(certificate) is not StoreCertificate
            or event not in _CERTIFICATE_EVENTS
        ):
            raise TypeError("certificate is a StoreCertificate, on its events only")
        if (not_after is None) != (days_left is None) or (
            not_after is not None
            and (
                type(not_after) is not datetime
                or not_after.tzinfo is None
                or type(days_left) is not int
                or event is not LogEvent.STORE_CERTIFICATE_EXPIRING
            )
        ):
            raise TypeError("not_after and days_left go together, on the expiry")
        checkpoint = (realm, covered_writes, covered_rows)
        if event is LogEvent.CUSTODY_CHECKPOINT_WRITTEN:
            if type(realm) is not str or _REALM.fullmatch(realm) is None:
                raise TypeError("realm must be a realm identifier")
            _validate_optional_count(covered_writes, "covered_writes")
            _validate_optional_count(covered_rows, "covered_rows")
        elif checkpoint != (None, None, None):
            raise TypeError("realm and its counts are for the checkpoint only")
        if figures is not None:
            if event not in _FIGURE_EVENTS:
                raise TypeError("figures are for the dreaming events only")
            for name, value in figures.items():
                if type(name) is not str or not _ADAPTER_CODE.fullmatch(name):
                    raise TypeError("a figure needs a safe name")
                if type(value) is not int or value < 0:
                    raise TypeError("a figure must be a non-negative integer")

        self._logger.log(
            level,
            _LogPayload(
                event=event.value,
                instance_id=str(instance_id) if instance_id is not None else None,
                correlation_id=(
                    str(correlation_id) if correlation_id is not None else None
                ),
                operation=operation.value if operation is not None else None,
                transport=transport.value if transport is not None else None,
                outcome_code=(outcome_code.value if outcome_code is not None else None),
                duration_ms=safe_duration_ms,
                query_embedding_wait_ms=safe_wait_ms,
                dependency=dependency.value if dependency is not None else None,
                failure_code=(failure_code.value if failure_code is not None else None),
                detail=detail,
                adapter_code=adapter_code,
                retry_attempt=retry_attempt,
                exception_type=exception_type,
                stack_location=stack_location,
                delivered=delivered,
                failed=failed,
                remaining=remaining,
                evidence_id=str(evidence_id) if evidence_id is not None else None,
                work_id=work_id,
                candidate_id=(str(candidate_id) if candidate_id is not None else None),
                proposal_id=str(proposal_id) if proposal_id is not None else None,
                relationship_id=(
                    str(relationship_id) if relationship_id is not None else None
                ),
                similarity=(round(similarity, 6) if similarity is not None else None),
                canary=canary,
                drift_state=drift_state,
                certificate=certificate.value if certificate is not None else None,
                not_after=(
                    not_after.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if not_after is not None
                    else None
                ),
                days_left=days_left,
                realm=realm,
                covered_writes=covered_writes,
                covered_rows=covered_rows,
                figures=dict(figures) if figures is not None else None,
            ),
        )


def _validate_optional_duration(value: float | None, field: str) -> float | None:
    if value is None:
        return None
    refusal = f"{field} must be a finite non-negative number"
    if type(value) not in {int, float}:
        raise TypeError(refusal)
    try:
        safe_value = float(value)
    except OverflowError:
        raise TypeError(refusal) from None
    if not math.isfinite(safe_value) or safe_value < 0:
        raise TypeError(refusal)
    return safe_value


def _validate_optional_count(value: int | None, field: str) -> None:
    if value is None:
        return
    if type(value) is not int or value < 0:
        raise TypeError(f"{field} must be a non-negative integer")


def _validate_optional_stack_location(value: str | None) -> None:
    if value is None:
        return
    if type(value) is not str or len(value) > 140:
        raise TypeError("stack_location must be a basename and line number")
    basename, separator, line = value.rpartition(":")
    if (
        separator != ":"
        or _STACK_BASENAME.fullmatch(basename) is None
        or not line.isascii()
        or not line.isdecimal()
        or int(line) < 1
    ):
        raise TypeError("stack_location must be a basename and line number")


def contain_dependency_loggers() -> None:
    """Quarantine the dependencies that log outside Cairn's vocabulary.

    The OpenAI SDK and its transports log provider-controlled values: the
    x-request-id, the reason phrase and the response headers, and I-32
    permits application-owned structured events only. Each namespace
    root gets a NullHandler and stops propagating; a NullHandler alone is
    insufficient while propagation remains enabled. Children propagate to
    their contained root. A handler someone installs on a child logger
    directly is not removed: that is a deliberate act, not an accident.
    Idempotent, so whatever builds a dependency client may call it first.
    """
    for name in ("openai", "httpx2", "httpcore2"):
        dependency = logging.getLogger(name)
        dependency.handlers = [logging.NullHandler()]
        dependency.propagate = False


_quiet_driver_logs = ContextVar("quiet_postgres_driver_logs", default=False)
_quiet_pool = ContextVar("quiet_postgres_pool", default=False)
_driver_filter_lock = threading.Lock()
_driver_filter_users = 0
_filtered_driver_loggers: set[logging.Logger] = set()
_RESTORE_POOL = "cairn-restore-catalogue"
_PROVISIONING_LOGGERS = ("psycopg", "psycopg.transaction")


def _allow_driver_log(record: logging.LogRecord) -> bool:
    return not (
        _quiet_driver_logs.get()
        and (_quiet_pool.get() or record.name in _PROVISIONING_LOGGERS)
    )


def _allow_pool_log(record: logging.LogRecord) -> bool:
    # close() can time out waiting for a worker. Keep filtering that pool's
    # threads even if they outlive its close and the restore's context.
    return not threading.current_thread().name.startswith(_RESTORE_POOL + "-")


def postgres_pool_name() -> str:
    return _RESTORE_POOL if _quiet_pool.get() else "cairn-catalogue"


@contextmanager
def quiet_postgres_driver(*, include_workers: bool = False) -> Iterator[None]:
    """Filter at the source, before direct or buffering handlers run."""
    global _driver_filter_users
    with _driver_filter_lock:
        loggers = {logging.getLogger(name) for name in _PROVISIONING_LOGGERS}
        if include_workers:
            # Pool workers start in their own context. The installed pool
            # logs connection errors on psycopg.pool, with the error as an arg.
            loggers.update(
                logger
                for name, logger in logging.Logger.manager.loggerDict.copy().items()
                if name.split(".")[0] in {"psycopg", "psycopg_pool"}
                and isinstance(logger, logging.Logger)
            )
            for logger in loggers:
                logger.addFilter(_allow_pool_log)
        for logger in loggers - _filtered_driver_loggers:
            logger.addFilter(_allow_driver_log)
        _filtered_driver_loggers.update(loggers)
        _driver_filter_users += 1
    token = _quiet_driver_logs.set(True)
    pool_token = _quiet_pool.set(include_workers or _quiet_pool.get())
    try:
        yield
    finally:
        _quiet_pool.reset(pool_token)
        _quiet_driver_logs.reset(token)
        with _driver_filter_lock:
            _driver_filter_users -= 1
            if _driver_filter_users == 0:
                for logger in _filtered_driver_loggers:
                    logger.removeFilter(_allow_driver_log)
                _filtered_driver_loggers.clear()


def configure_logging(stream: TextIO) -> SafeLogger:
    # Own the dependency namespaces before composition constructs anything.
    contain_dependency_loggers()

    handler = logging.StreamHandler(stream)
    handler.setFormatter(_SafeJsonFormatter())
    logger = logging.Logger("cairn.safe", level=logging.DEBUG)
    logger.addHandler(handler)
    logger.propagate = False
    return SafeLogger(logger)
