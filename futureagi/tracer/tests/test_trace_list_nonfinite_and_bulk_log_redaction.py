"""Regression tests for non-Observe trace list float sanitization and safe bulk-ingestion failure logging."""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import DatabaseError

from tracer.utils import trace_ingestion


class _StubGm:
    def success_response(self, payload):
        return ("ok", payload)

    def custom_error_response(self, status_code, message, **extra):
        return ("error", (status_code, message, extra))


@pytest.mark.django_db
def test_bulk_create_observation_span_task_logs_batch_failure_without_span_values():
    """Bulk span ingestion failures must log error codes only, never raw span values."""
    secret_span_value = "SENSITIVE_SPAN_VALUE_XYZ_98765"
    cause = Exception(f'invalid input syntax for type json: "{secret_span_value}"')
    cause.sqlstate = "22P02"
    cause.diag = SimpleNamespace(column_name="input", constraint_name=None)
    db_exc = DatabaseError(f"COPY failed on value {secret_span_value}")
    db_exc.__cause__ = cause

    with (
        mock.patch.object(
            trace_ingestion.payload_storage,
            "retrieve",
            return_value=b'{"resourceSpans": []}',
        ),
        mock.patch.object(
            trace_ingestion,
            "deserialize_trace_payload",
            side_effect=db_exc,
        ),
        mock.patch.object(trace_ingestion, "logger") as mock_logger,
        pytest.raises(DatabaseError),
    ):
        trace_ingestion.bulk_create_observation_span_task(
            "trace:payload:test-key",
            organization_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            payload_format="json",
        )

    mock_logger.exception.assert_not_called()
    mock_logger.error.assert_called_once_with(
        "trace_ingestion_bulk_processing_failed",
        payload_key="trace:payload:test-key",
        payload_format="json",
        error="DatabaseError",
        sqlstate="22P02",
        column="input",
        constraint=None,
    )
    logged_repr = repr(mock_logger.error.call_args)
    assert secret_span_value not in logged_repr


@pytest.mark.parametrize(
    ("attempt", "expected_event"),
    [
        (0, "pii_scrub_batch_retried"),
        (len(trace_ingestion.PII_SCRUB_RETRY_DELAYS), "pii_scrub_batch_dropped"),
    ],
)
def test_bulk_create_observation_span_task_pii_retry_omits_exception_message(
    attempt: int, expected_event: str
) -> None:
    """PII scrub retries and drops must log exception class names, never span text."""
    from tracer.utils.pii_scrubber import PIIScrubError

    secret_span_value = "SENSITIVE_PII_SPAN_VALUE_ABC_43210"
    scrub_exc = PIIScrubError(f"scrubber choked on span value {secret_span_value}")
    scrub_exc.__cause__ = ValueError(f"inner raw value {secret_span_value}")
    spans = [
        {"project_name": "proj", "attributes": {"fi.input.value": secret_span_value}}
    ]
    task = trace_ingestion.bulk_create_observation_span_task

    with (
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
        mock.patch.object(
            trace_ingestion.transaction, "atomic", contextlib.nullcontext
        ),
        mock.patch.object(
            trace_ingestion.payload_storage,
            "retrieve",
            return_value=b'{"resourceSpans": []}',
        ),
        mock.patch.object(
            trace_ingestion.payload_storage,
            "store",
            return_value="trace:payload:retry-key",
        ),
        mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
        mock.patch.object(trace_ingestion, "_parse_otel_request", return_value=spans),
        mock.patch.object(trace_ingestion, "normalize_span_attributes"),
        mock.patch.object(
            trace_ingestion,
            "get_pii_settings_for_projects",
            return_value={"proj": True},
        ),
        mock.patch.object(
            trace_ingestion, "scrub_pii_in_span_batch", side_effect=scrub_exc
        ),
        mock.patch.object(task, "apply_async") as mock_apply,
        mock.patch.object(trace_ingestion, "logger") as mock_logger,
    ):
        task._original_func(
            "trace:payload:test-key",
            organization_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            payload_format="json",
            pii_scrub_attempt=attempt,
        )

    mock_logger.exception.assert_not_called()
    mock_logger.error.assert_not_called()
    mock_logger.warning.assert_called_once_with(
        expected_event,
        attempt=attempt,
        error="PIIScrubError (ValueError)",
    )
    assert secret_span_value not in repr(mock_logger.warning.call_args)
    assert secret_span_value not in repr(mock_apply.call_args)
