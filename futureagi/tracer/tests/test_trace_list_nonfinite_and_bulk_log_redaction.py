"""Regression tests for non-Observe trace list float sanitization and safe bulk-ingestion failure logging."""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import DatabaseError

from tracer.utils import trace_ingestion
from tracer.views import trace as trace_view


class _StubGm:
    def success_response(self, payload):
        return ("ok", payload)

    def custom_error_response(self, status_code, message, **extra):
        return ("error", (status_code, message, extra))


def test_prototype_trace_list_sanitizes_nonfinite_floats():
    """TraceView._list_traces_clickhouse must sanitize NaN/Inf floats in table rows."""
    project_id = str(uuid.uuid4())
    project_version_id = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    span_id = str(uuid.uuid4())
    now = datetime(2026, 12, 14, 0, 0, 0, tzinfo=UTC)

    row = {
        "trace_id": trace_id,
        "root_span_id": span_id,
        "project_id": project_id,
        "project_version_id": project_version_id,
        "start_time": now,
        "end_time": now,
        "start_hour": now,
        "latency_ms": float("inf"),
        "cost": float("nan"),
        "total_cost": float("-inf"),
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "status": "OK",
        "name": "root",
        "observation_type": "llm",
        "model": "gpt-4o",
        "session_id": "",
        "user_id": "",
        "metadata_json": "{}",
        "span_attributes": "{}",
        "attrs_string": {},
        "attrs_number": {"custom_metric": float("nan")},
        "attrs_bool": {},
        "service_name": "svc",
        "_root_version": 1,
    }

    from tracer.tests.test_traces_of_session_pagination import (
        TestTracesOfSessionPagination,
    )

    bounded_page = TestTracesOfSessionPagination()._bounded_page([row], total=1)

    view = trace_view.TraceView()
    view._gm = _StubGm()
    request = SimpleNamespace(
        user=SimpleNamespace(id=uuid.uuid4(), is_authenticated=True),
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=SimpleNamespace(id=uuid.uuid4()),
        query_params={},
        data={},
        META={},
    )
    view.request = request

    content_row = {
        "trace_id": trace_id,
        "root_span_id": span_id,
        "id": span_id,
        "project_id": project_id,
        "project_version_id": project_version_id,
        "start_time": now,
        "start_hour": now,
        "service_name": "svc",
        "_root_version": 1,
        "_version": 1,
        "input": "hello",
        "output": "world",
        "span_attributes": "{}",
        "attrs_string": {},
        "attrs_number": {"custom_metric": float("nan")},
        "attrs_bool": {},
    }
    analytics = mock.MagicMock()
    analytics.execute_ch_query.side_effect = lambda query, params, **kw: (
        SimpleNamespace(
            data=[content_row] if (params or {}).get("content_physical_keys") else []
        )
    )

    noop_gate = SimpleNamespace(
        attributes=lambda span_attributes, _page_trace: span_attributes,
        payload=lambda _entry, _span_attributes, _page_trace: None,
    )

    with (
        mock.patch("tracer.views.trace._project_version_queryset_for_request") as scope,
        mock.patch("tracer.views.trace.CustomEvalConfig") as configs,
        mock.patch(
            "tracer.views.trace.get_annotation_labels_for_project", return_value=[]
        ),
        mock.patch(
            "tracer.views.trace._build_annotation_map_from_scores", return_value={}
        ),
        mock.patch(
            "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
            return_value=bounded_page,
        ),
        mock.patch("tracer.views.trace._trace_row_gate", return_value=noop_gate),
        mock.patch(
            "tracer.services.clickhouse.v2.query_builders.trace_list.TraceListQueryBuilderV2.content_root_rows_match",
            return_value=True,
        ),
    ):
        scope.return_value.get.return_value = SimpleNamespace(project_id=project_id)
        configs.objects.filter.return_value.select_related.return_value = []
        status_label, payload = view._list_traces_clickhouse(
            request,
            project_version_id=project_version_id,
            analytics=analytics,
            query_params={
                "filters": [],
                "sort_params": [],
                "page_number": 0,
                "page_size": 10,
            },
        )

    assert status_label == "ok", payload
    assert len(payload["table"]) == 1
    # Must serialize as strict RFC-8259 JSON without NaN/Infinity tokens.
    serialized = json.dumps(payload["table"], allow_nan=False, default=str)
    assert "NaN" not in serialized
    assert "Infinity" not in serialized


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
