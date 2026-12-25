import inspect
import json
import logging
import re
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from cairn.operations.metrics import DriftCheckOutcome, Metrics
from cairn.projection.embedding import EMBEDDING_CANARIES
from cairn.runtime import logging as runtime_logging
from cairn.runtime.logging import (
    CANARY_POSITIONS,
    QUERY_EMBEDDING_WAITS,
    Dependency,
    LogEvent,
    Operation,
    OutcomeCode,
    RuntimeFailureCode,
    SafeLogger,
    StoreCertificate,
    Transport,
    configure_logging,
    record_query_embedding_wait,
)

SENTINEL = "super-secret-value"
CORRELATION_ID = UUID("11111111-1111-4111-8111-111111111111")


def test_safe_logger_emits_one_json_object_with_allowed_fields() -> None:
    stream = StringIO()
    logger = configure_logging(stream)

    logger.emit(
        LogEvent.REQUEST_COMPLETED, correlation_id=CORRELATION_ID, transport=None
    )

    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload == {
        "correlation_id": "11111111-1111-4111-8111-111111111111",
        "event": "request_completed",
        "time": payload["time"],
    }
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z",
        payload["time"],
    )


def test_safe_logger_rejects_unknown_field_name() -> None:
    stream = StringIO()
    logger = configure_logging(stream)

    with pytest.raises(TypeError):
        cast(Any, logger).emit(
            LogEvent.REQUEST_COMPLETED,
            submitted_text=SENTINEL,
        )

    assert stream.getvalue() == ""


def test_safe_logger_requires_event_positionally() -> None:
    stream = StringIO()
    logger = configure_logging(stream)

    with pytest.raises(TypeError):
        cast(Any, logger).emit(event=LogEvent.REQUEST_COMPLETED)

    assert stream.getvalue() == ""


def test_exception_event_omits_exception_message() -> None:
    stream = StringIO()
    logger = configure_logging(stream)
    rejected_stream = StringIO()
    rejected_logger = configure_logging(rejected_stream)

    try:
        raise RuntimeError(SENTINEL)
    except RuntimeError as error:
        with pytest.raises(TypeError):
            cast(Any, rejected_logger).emit(
                LogEvent.REQUEST_COMPLETED,
                instance_id=error,
            )
        logger.emit(
            LogEvent.REQUEST_COMPLETED,
            transport=None,
            outcome_code=OutcomeCode.INTERNAL_ERROR,
            exception_type=type(error).__name__,
            stack_location="middleware.py:42",
        )

    payload = json.loads(stream.getvalue())
    assert payload["exception_type"] == "RuntimeError"
    assert payload["stack_location"] == "middleware.py:42"
    assert SENTINEL not in stream.getvalue()
    assert rejected_stream.getvalue() == ""
    assert SENTINEL not in rejected_stream.getvalue()


def test_logging_configuration_silences_the_dependency_namespaces(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """I-32: the OpenAI SDK and its transports log provider-controlled
    values. Cairn owns the process logging boundary, so configuring its safe
    logger must quarantine each dependency namespace rather than one known
    child.
    """
    dependencies = [
        logging.getLogger("openai"),
        logging.getLogger("openai._base_client"),
        logging.getLogger("httpx2.client"),
    ]
    originals = [
        (logger.handlers[:], logger.level, logger.propagate, logger.disabled)
        for logger in dependencies
    ]
    try:
        for dependency in dependencies:
            dependency.handlers = []
            dependency.setLevel(logging.DEBUG)
            dependency.propagate = True
            dependency.disabled = False
        safe_stream = StringIO()

        configure_logging(safe_stream)
        dependencies[1].error("unsafe dependency response: %s", SENTINEL)
        dependencies[2].warning("unsafe dependency reason: %s", SENTINEL)

        assert SENTINEL not in caplog.text
        assert safe_stream.getvalue() == ""
    finally:
        for dependency, original in zip(dependencies, originals, strict=True):
            handlers, level, propagate, disabled = original
            dependency.handlers = handlers
            dependency.setLevel(level)
            dependency.propagate = propagate
            dependency.disabled = disabled


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("level", True, id="boolean-level"),
        pytest.param(
            "correlation_id",
            RuntimeError(SENTINEL),
            id="exception-correlation-id",
        ),
        pytest.param("operation", SENTINEL, id="string-operation"),
        pytest.param("outcome_code", SENTINEL, id="unsafe-outcome-code"),
        pytest.param("outcome_code", "password123", id="secret-shaped-outcome"),
        pytest.param("duration_ms", True, id="boolean-duration"),
        pytest.param("duration_ms", float("nan"), id="non-finite-duration"),
        pytest.param("duration_ms", 10**400, id="unrepresentable-duration"),
        pytest.param("dependency", SENTINEL, id="unsafe-dependency"),
        pytest.param("dependency", "secret_token", id="secret-shaped-dependency"),
        pytest.param("failure_code", SENTINEL, id="unsafe-runtime-failure"),
        pytest.param(
            "failure_code",
            "password123",
            id="secret-shaped-runtime-failure",
        ),
        pytest.param("retry_attempt", True, id="boolean-retry-attempt"),
        pytest.param("retry_attempt", -1, id="negative-retry-attempt"),
        pytest.param(
            "exception_type",
            RuntimeError(SENTINEL),
            id="exception-as-exception-type",
        ),
        pytest.param(
            "stack_location",
            f"/tmp/{SENTINEL}.py:42",
            id="absolute-stack-path",
        ),
        pytest.param(
            "stack_location",
            f"{SENTINEL}.py:42",
            id="unsafe-stack-basename",
        ),
    ],
)
def test_safe_logger_rejects_unsafe_allowed_field_before_writing(
    field: str,
    value: object,
) -> None:
    stream = StringIO()
    logger = configure_logging(stream)

    with pytest.raises(TypeError):
        cast(Any, logger).emit(
            LogEvent.REQUEST_COMPLETED,
            **{field: value},
        )

    assert stream.getvalue() == ""


def test_safe_logger_accepts_all_safe_field_forms() -> None:
    stream = StringIO()
    logger = configure_logging(stream)

    logger.emit(
        LogEvent.REQUEST_COMPLETED,
        transport=None,
        level=logging.WARNING,
        instance_id=CORRELATION_ID,
        correlation_id=CORRELATION_ID,
        operation=Operation.HEALTH_LIVE,
        outcome_code=OutcomeCode.INTERNAL_ERROR,
        duration_ms=1.25,
        query_embedding_wait_ms=0.75,
        dependency=Dependency.CATALOGUE,
        failure_code=RuntimeFailureCode.ALREADY_LOCKED,
        retry_attempt=0,
        exception_type="RuntimeError",
        stack_location="middleware.py:42",
    )

    payload = json.loads(stream.getvalue())
    assert payload["event"] == "request_completed"
    assert payload["instance_id"] == str(CORRELATION_ID)
    assert payload["correlation_id"] == str(CORRELATION_ID)
    assert payload["operation"] == "health_live"
    assert payload["outcome_code"] == "internal_error"
    assert payload["duration_ms"] == 1.25
    assert payload["query_embedding_wait_ms"] == 0.75
    assert payload["dependency"] == "catalogue"
    assert payload["failure_code"] == "already_locked"
    assert payload["retry_attempt"] == 0
    assert payload["exception_type"] == "RuntimeError"
    assert payload["stack_location"] == "middleware.py:42"


def test_every_log_event_has_an_emitter_and_the_retired_fields_are_gone() -> None:
    package = Path(runtime_logging.__file__).parents[1]
    named: set[str] = set()
    for path in package.rglob("*.py"):
        if path != Path(runtime_logging.__file__):
            named |= set(re.findall(r"\bLogEvent\.(\w+)", path.read_text("utf-8")))
    assert set(LogEvent.__members__) - named == set()
    accepted = inspect.signature(SafeLogger.emit).parameters
    assert not {"chunk_size", "failure_shape"} & set(accepted)


@pytest.mark.parametrize(
    "value",
    [SENTINEL, "12.5", float("nan"), float("inf"), -0.5, True, 10**400, [1.0]],
)
def test_the_query_embedding_wait_is_only_ever_a_finite_non_negative_number(
    value: object,
) -> None:
    """Slice 7, S5 restated: the wait is a duration, never content."""
    stream = StringIO()
    with pytest.raises(TypeError, match="query_embedding_wait_ms"):
        cast(Any, configure_logging(stream)).emit(
            LogEvent.REQUEST_COMPLETED, transport=None, query_embedding_wait_ms=value
        )
    assert stream.getvalue() == ""


def test_the_query_embedding_wait_is_refused_on_any_other_event() -> None:
    stream = StringIO()
    for event in (LogEvent.RUNTIME_STARTED, LogEvent.CATALOGUE_VERIFIED):
        with pytest.raises(TypeError, match="request_completed only"):
            configure_logging(stream).emit(
                event, transport=None, query_embedding_wait_ms=1.0
            )
    assert stream.getvalue() == ""


@pytest.mark.parametrize(
    "value", [None, "1.0", float("nan"), float("-inf"), -1.0, False, 10**400]
)
def test_the_recorder_refuses_what_the_logger_would_at_the_source(
    value: object,
) -> None:
    """The only writer of the request's waits validates as the logger
    does, so a bad value fails in the request and never reaches the list."""
    waits: list[float] = []
    token = QUERY_EMBEDDING_WAITS.set(waits)
    try:
        with pytest.raises(TypeError, match="query_embedding_wait_ms"):
            record_query_embedding_wait(cast(Any, value))
        record_query_embedding_wait(0)
        record_query_embedding_wait(2.5)
    finally:
        QUERY_EMBEDDING_WAITS.reset(token)
    assert waits == [0.0, 2.5] and all(type(wait) is float for wait in waits)


def test_safe_logger_accepts_the_repair_events() -> None:
    # I-99: the startup and CLI repair report counts and a class name,
    # never a fact identity, scope or body.
    stream = StringIO()
    logger = configure_logging(stream)

    logger.emit(
        LogEvent.PROJECTION_REPAIR_OVER_CAP,
        transport=None,
        level=logging.WARNING,
        remaining=7,
    )
    logger.emit(LogEvent.PROJECTION_REPAIR_ENQUEUED, transport=None, remaining=3)
    logger.emit(
        LogEvent.PROJECTION_REPAIR_UNREPAIRABLE,
        transport=None,
        level=logging.WARNING,
        failed=2,
    )
    logger.emit(
        LogEvent.PROJECTION_REPAIR_FAILED,
        transport=None,
        exception_type="RuntimeError",
    )

    payloads = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [payload["event"] for payload in payloads] == [
        "projection_repair_over_cap",
        "projection_repair_enqueued",
        "projection_repair_unrepairable",
        "projection_repair_failed",
    ]
    assert payloads[0]["remaining"] == 7
    assert payloads[1]["remaining"] == 3
    assert payloads[2]["failed"] == 2
    assert payloads[3]["exception_type"] == "RuntimeError"


def test_the_drift_events_carry_a_bounded_similarity_and_canary() -> None:
    stream = StringIO()
    logger = configure_logging(stream)
    logger.emit(
        LogEvent.EMBEDDING_DRIFT_DETECTED,
        level=logging.ERROR,
        transport=None,
        instance_id=CORRELATION_ID,
        adapter_code="embedding_drift",
        similarity=0.98765432,
        canary=5,
    )
    logger.emit(LogEvent.EMBEDDING_REFERENCES_TAKEN, transport=None, similarity=1.0)
    logger.emit(
        LogEvent.EMBEDDING_DRIFT_CHECK_FAILED,
        transport=None,
        adapter_code="embedding_unavailable",
    )
    # Drift recorded earlier, found by a start.
    logger.emit(
        LogEvent.EMBEDDING_DRIFT_HELD,
        level=logging.ERROR,
        transport=None,
        adapter_code="embedding_drift",
        similarity=-0.25,
        canary=0,
        drift_state="pending",
    )
    # A drift row the store refused.
    logger.emit(
        LogEvent.EMBEDDING_DRIFT_UNSAVED,
        level=logging.ERROR,
        transport=None,
        adapter_code="index_store_failed",
    )
    detected, taken, failed, held, unsaved = (
        json.loads(line) for line in stream.getvalue().splitlines()
    )
    assert unsaved["event"] == "embedding_drift_unsaved"
    assert unsaved["adapter_code"] == "index_store_failed"
    assert "similarity" not in unsaved
    assert detected["event"] == "embedding_drift_detected"
    assert (detected["similarity"], detected["canary"]) == (0.987654, 5)
    assert detected["adapter_code"] == "embedding_drift"
    assert held["event"] == "embedding_drift_held"
    assert (held["similarity"], held["canary"]) == (-0.25, 0)
    assert held["drift_state"] == "pending"
    assert "drift_state" not in detected and "drift_state" not in unsaved
    assert (taken["event"], taken["similarity"]) == ("embedding_references_taken", 1.0)
    assert failed["event"] == "embedding_drift_check_failed"
    assert "similarity" not in failed and "canary" not in failed


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("similarity", 1.5),
        ("similarity", -1.01),
        ("similarity", float("nan")),
        ("similarity", 1),
        ("similarity", "0.9"),
        ("canary", -1),
        ("canary", 8),
        ("canary", True),
    ],
)
def test_the_drift_fields_refuse_anything_but_a_cosine_and_a_position(
    field: str, value: object
) -> None:
    stream = StringIO()
    with pytest.raises(TypeError):
        cast(Any, configure_logging(stream)).emit(
            LogEvent.EMBEDDING_DRIFT_UNCONFIRMED, transport=None, **{field: value}
        )
    assert stream.getvalue() == ""


def test_the_canary_positions_are_the_two_sides_of_every_canary() -> None:
    assert CANARY_POSITIONS == 2 * len(EMBEDDING_CANARIES)
    stream = StringIO()
    configure_logging(stream).emit(
        LogEvent.EMBEDDING_DRIFT_SUSPECTED,
        transport=None,
        adapter_code="embedding_unavailable",
        similarity=0.5,
        canary=CANARY_POSITIONS - 1,
    )
    assert json.loads(stream.getvalue())["canary"] == 7


def test_the_drift_fields_are_refused_on_every_other_event() -> None:
    stream = StringIO()
    for event in (LogEvent.EMBEDDING_DRIFT_CHECK_FAILED, LogEvent.RUNTIME_STARTED):
        for field, value in (("similarity", 0.5), ("canary", 1)):
            with pytest.raises(TypeError, match="drift events only"):
                cast(Any, configure_logging(stream)).emit(
                    event, transport=None, **{field: value}
                )
    assert stream.getvalue() == ""


def test_metrics_count_drift_checks_and_keep_the_last_similarity() -> None:
    metrics = Metrics()
    assert "cairn_embedding_drift_min_similarity NaN" in metrics.render()[0].decode()
    metrics.observe_drift_check(DriftCheckOutcome.MATCH, 0.99999)
    metrics.observe_drift_check(DriftCheckOutcome.UNAVAILABLE)
    metrics.observe_drift_check(DriftCheckOutcome.SUSPECTED, 0.25)
    metrics.observe_drift_check(DriftCheckOutcome.DRIFT, 0.5)
    text = metrics.render()[0].decode()
    for outcome in ("match", "unavailable", "suspected", "drift"):
        assert f'cairn_embedding_drift_checks_total{{outcome="{outcome}"}} 1.0' in text
    assert "cairn_embedding_drift_min_similarity 0.5" in text
    with pytest.raises(TypeError):
        metrics.observe_drift_check(cast(Any, "match"))
    for similarity in (float("inf"), 2.0, 1):
        with pytest.raises(TypeError):
            metrics.observe_drift_check(DriftCheckOutcome.MATCH, cast(Any, similarity))


def test_metrics_hold_the_drift_held_gauge_at_zero_or_one() -> None:
    metrics = Metrics()
    assert "cairn_embedding_drift_held 0.0" in metrics.render()[0].decode()
    metrics.set_drift_held(True)
    assert "cairn_embedding_drift_held 1.0" in metrics.render()[0].decode()
    metrics.set_drift_held(False)
    assert "cairn_embedding_drift_held 0.0" in metrics.render()[0].decode()
    for value in (1, "true", None):
        with pytest.raises(TypeError):
            metrics.set_drift_held(cast(Any, value))


def test_metrics_reject_unknown_operation_label() -> None:
    metrics = Metrics()

    with pytest.raises(TypeError):
        metrics.observe_request(
            cast(Any, "submitted_text"),
            transport=Transport.REST,
            outcome_code=OutcomeCode.SUCCESS,
            duration_ms=1.0,
        )


def test_metrics_render_has_no_identity_or_submitted_text() -> None:
    metrics = Metrics()

    with pytest.raises(TypeError):
        cast(Any, metrics).observe_request(
            Operation.HEALTH_LIVE,
            transport=Transport.REST,
            outcome_code=OutcomeCode.SUCCESS,
            duration_ms=1.0,
            instance_id=CORRELATION_ID,
        )
    with pytest.raises(TypeError):
        cast(Any, metrics).observe_request(
            Operation.HEALTH_LIVE,
            transport=Transport.REST,
            outcome_code=OutcomeCode.SUCCESS,
            duration_ms=1.0,
            submitted_text=SENTINEL,
        )
    metrics.observe_request(
        Operation.HEALTH_LIVE,
        transport=Transport.REST,
        outcome_code=OutcomeCode.SUCCESS,
        duration_ms=1.0,
    )
    rendered, _ = metrics.render()
    text = rendered.decode("utf-8")

    # Rendered alphabetically by the client, not in declaration order.
    assert (
        text.count('operation="health_live",outcome_code="success",transport="rest"')
        >= 2
    )
    assert SENTINEL not in text
    assert str(CORRELATION_ID) not in text


@pytest.mark.parametrize("duration_ms", [True, float("nan"), -1.0, 10**400])
def test_metrics_rejects_invalid_duration(duration_ms: object) -> None:
    metrics = Metrics()

    with pytest.raises(TypeError):
        metrics.observe_request(
            Operation.HEALTH_LIVE,
            transport=Transport.REST,
            outcome_code=OutcomeCode.SUCCESS,
            duration_ms=cast(Any, duration_ms),
        )


@pytest.mark.parametrize(
    ("event", "value"),
    [
        (LogEvent.EMBEDDING_DRIFT_HELD, "open"),
        (LogEvent.EMBEDDING_DRIFT_HELD, ""),
        (LogEvent.EMBEDDING_DRIFT_DETECTED, "confirmed"),
        (LogEvent.RUNTIME_STARTED, "pending"),
    ],
)
def test_the_drift_state_is_pending_or_confirmed_on_the_held_event_only(
    event: LogEvent, value: str
) -> None:
    stream = StringIO()
    with pytest.raises(TypeError):
        configure_logging(stream).emit(event, transport=None, drift_state=value)
    assert stream.getvalue() == ""


class _Reports:
    """A drift index's reports, as ``_report_drift`` takes them."""

    def __init__(self, confirmations: list[tuple[float, int]], failures: int) -> None:
        self.reports = (confirmations, failures)
        self.drift_hold = bool(confirmations)

    def take_drift_reports(self) -> tuple[list[tuple[float, int]], int]:
        reports, self.reports = self.reports, ([], 0)
        return reports


def test_the_drift_reporter_reports_each_confirmation_and_failure_once() -> None:
    """Two failed drift-state writes in one pass are two lines; a
    confirmation is counted and logged once; a second call finds nothing."""
    from cairn.runtime.composition import _report_drift

    stream = StringIO()
    logger = configure_logging(stream)
    metrics = Metrics()
    index = _Reports([(0.25, 3)], 2)
    for _ in range(2):
        _report_drift(cast(Any, index), metrics, logger, CORRELATION_ID)
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [line["event"] for line in lines] == [
        "embedding_drift_detected",
        "embedding_drift_unsaved",
        "embedding_drift_unsaved",
    ]
    text = metrics.render()[0].decode()
    assert 'cairn_embedding_drift_checks_total{outcome="drift"} 1.0' in text
    assert "cairn_embedding_drift_held 1.0" in text


def test_the_checkpoint_event_carries_its_realm_counts_and_time() -> None:
    stream = StringIO()
    counts: dict[str, Any] = {"covered_writes": 2, "covered_rows": 5}
    configure_logging(stream).emit(
        LogEvent.CUSTODY_CHECKPOINT_WRITTEN,
        transport=None,
        duration_ms=1.5,
        realm="local",
        **counts,
    )
    payload = json.loads(stream.getvalue())
    del payload["time"]
    assert payload == {
        "event": "custody_checkpoint_written",
        "duration_ms": 1.5,
        "realm": "local",
        **counts,
    }


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        (LogEvent.CUSTODY_CHECKPOINT_WRITTEN, {}),
        (LogEvent.CUSTODY_CHECKPOINT_WRITTEN, {"realm": "A secret"}),
        (LogEvent.CUSTODY_CHECKPOINT_WRITTEN, {"realm": "local", "covered_rows": -1}),
        (
            LogEvent.CUSTODY_CHECKPOINT_WRITTEN,
            {"realm": "local", "covered_writes": "x"},
        ),
        (LogEvent.RUNTIME_STARTED, {"realm": "local"}),
        (LogEvent.RUNTIME_STARTED, {"covered_rows": 1}),
        (LogEvent.RUNTIME_STARTED, {"covered_writes": 1}),
    ],
)
def test_the_checkpoint_fields_are_refused_when_malformed_or_elsewhere(
    event: LogEvent, fields: dict[str, Any]
) -> None:
    stream = StringIO()
    with pytest.raises(TypeError):
        configure_logging(stream).emit(event, transport=None, **fields)
    assert stream.getvalue() == ""


def test_the_store_certificate_events_carry_their_role_end_and_days() -> None:
    stream = StringIO()
    logger = configure_logging(stream)
    end = datetime(2028, 1, 9, 12, 30, 5, tzinfo=UTC)
    logger.emit(
        LogEvent.STORE_CERTIFICATE_EXPIRING,
        level=logging.WARNING,
        transport=None,
        certificate=StoreCertificate.SERVER,
        not_after=end,
        days_left=41,
    )
    logger.emit(
        LogEvent.STORE_CERTIFICATE_UNCHECKED,
        level=logging.WARNING,
        transport=None,
        certificate=StoreCertificate.CA,
    )
    first, second = (json.loads(line) for line in stream.getvalue().splitlines())
    assert {key: first[key] for key in first if key != "time"} == {
        "event": "store_certificate_expiring",
        "certificate": "server",
        "not_after": "2028-01-09T12:30:05Z",
        "days_left": 41,
    }
    assert {key: second[key] for key in second if key != "time"} == {
        "event": "store_certificate_unchecked",
        "certificate": "ca",
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"certificate": "server"},
        {"not_after": datetime(2028, 1, 1, tzinfo=UTC)},
        {"days_left": 3},
        {"not_after": datetime(2028, 1, 1), "days_left": 3},
        {"not_after": "2028-01-01T00:00:00Z", "days_left": 3},
        {"not_after": datetime(2028, 1, 1, tzinfo=UTC), "days_left": 3.0},
    ],
)
def test_the_store_certificate_fields_are_refused_when_malformed(
    fields: dict[str, object],
) -> None:
    stream = StringIO()
    with pytest.raises(TypeError):
        cast(Any, configure_logging(stream)).emit(
            LogEvent.STORE_CERTIFICATE_EXPIRING, transport=None, **fields
        )
    assert stream.getvalue() == ""


def test_the_store_certificate_fields_are_refused_on_any_other_event() -> None:
    stream = StringIO()
    logger = configure_logging(stream)
    with pytest.raises(TypeError, match="certificate"):
        logger.emit(
            LogEvent.RUNTIME_STARTED,
            transport=None,
            certificate=StoreCertificate.CA,
        )
    with pytest.raises(TypeError, match="not_after"):
        logger.emit(
            LogEvent.STORE_CERTIFICATE_UNCHECKED,
            transport=None,
            certificate=StoreCertificate.CA,
            not_after=datetime(2028, 1, 1, tzinfo=UTC),
            days_left=3,
        )
    assert stream.getvalue() == ""


@pytest.mark.parametrize(
    ("event", "field"),
    [
        (LogEvent.PROPOSAL_REASON_UNREADABLE, "proposal_id"),
        (LogEvent.RELATIONSHIP_REASON_UNREADABLE, "relationship_id"),
    ],
)
def test_an_unreadable_reason_event_names_its_record_and_no_other_does(
    event: LogEvent, field: str
) -> None:
    stream = StringIO()
    logger = configure_logging(stream)
    named: dict[str, Any] = {field: CORRELATION_ID}
    logger.emit(
        event,
        level=logging.WARNING,
        transport=None,
        correlation_id=CORRELATION_ID,
        **named,
    )
    payload = json.loads(stream.getvalue())
    assert payload == {
        "correlation_id": str(CORRELATION_ID),
        "event": event.value,
        field: str(CORRELATION_ID),
        "time": payload["time"],
    }
    for other, value in (
        (event, SENTINEL),
        (LogEvent.FACT_BODY_UNREADABLE, CORRELATION_ID),
    ):
        refused: dict[str, Any] = {field: value}
        with pytest.raises(TypeError, match=f"^{field} is a UUID, on its event"):
            logger.emit(other, transport=None, **refused)
    assert len(stream.getvalue().splitlines()) == 1
