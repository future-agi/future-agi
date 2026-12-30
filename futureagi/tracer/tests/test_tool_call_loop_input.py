"""The trace evaluator reads real stored calls, not caller-supplied summaries."""

import json
import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from model_hub.management.commands.seed_system_evals import (
    _yaml_to_template_fields,
    load_yaml_evals,
)
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError
from tracer.tests._tdb_seed import seed_spans, seed_trace


@pytest.fixture
def loop_template(db):
    definition = next(
        e for e in load_yaml_evals() if e["name"] == "tool_call_loop_repetition"
    )
    return EvalTemplate.objects.create(**_yaml_to_template_fields(definition))


def record(project, source, *, progress=False, count=3):
    trace = Trace(id=uuid.uuid4(), project=project, name="synthetic tool trace")
    if source == "postgres":
        trace.save()
    else:
        seed_trace(trace)
    start = timezone.now() - timedelta(minutes=1)
    spans = [
        ObservationSpan(
            id=f"loop-{uuid.uuid4().hex[:16]}",
            project=project,
            trace=trace,
            name="tool execution",
            observation_type="tool",
            start_time=start + timedelta(seconds=i),
            end_time=start + timedelta(seconds=i, milliseconds=100),
            input=json.dumps({"id": "job-1"}),
            output={"status": i if progress else "waiting"},
            span_attributes={"tool.name": "poll"},
            status="OK",
        )
        for i in range(count)
    ]
    # Deliberately write in reverse arrival order; evaluation uses event time.
    if source == "postgres":
        for span in reversed(spans):
            span.save()
    else:
        seed_spans(reversed(spans))
    return trace, spans


@pytest.mark.django_db
def test_preview_reads_ch_only_calls(auth_client, observe_project, loop_template):
    trace, _ = record(observe_project, "clickhouse")
    assert not Trace.objects.filter(id=trace.id).exists()
    assert not ObservationSpan.objects.filter(trace_id=trace.id).exists()
    response = auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(loop_template.id),
            "trace_id": str(trace.id),
            "model": "",
            "config": {"params": {"window_size": 8}, "mapping": {"output": "[]"}},
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    rendered = json.dumps(response.data)
    assert "exact_repeat" in rendered, response.data
    assert "job-1" in rendered
    assert "window_size=8" in rendered


@pytest.mark.django_db
def test_preview_does_not_use_caller_data_when_trace_is_unavailable(
    auth_client, loop_template
):
    response = auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(loop_template.id),
            "trace_id": str(uuid.uuid4()),
            "model": "",
            "mapping": {"output": "[]"},
            "trace_context": {"id": "caller supplied", "spans": []},
        },
        format="json",
    )
    assert response.status_code == 400
    assert "could not be loaded" in json.dumps(response.data)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error_type", "log_method", "event"),
    [
        (RuntimeError, "exception", "tool_call_loop_preview_failed"),
        (
            EvalTelemetryReadError,
            "warning",
            "tool_call_loop_preview_telemetry_unavailable",
        ),
        (Trace.DoesNotExist, "warning", "tool_call_loop_preview_telemetry_unavailable"),
    ],
)
def test_preview_logs_read_failure_without_exposing_details(
    auth_client, loop_template, monkeypatch, error_type, log_method, event
):
    logger = Mock()
    monkeypatch.setattr("model_hub.views.separate_evals.logger", logger)

    def unavailable(*args, **kwargs):
        raise error_type("synthetic internal failure details")

    monkeypatch.setattr(
        "tracer.services.trajectdb.eval_loader.get_trace", unavailable
    )
    response = auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(loop_template.id),
            "trace_id": str(uuid.uuid4()),
            "model": "",
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.data["message"] == (
        "Tool-call telemetry could not be loaded. Please retry."
    )
    assert "synthetic internal failure details" not in json.dumps(response.data)
    getattr(logger, log_method).assert_called_once_with(event)
    if log_method == "warning":
        logger.exception.assert_not_called()


@pytest.mark.django_db
def test_preview_refuses_a_trace_from_an_unavailable_project(
    auth_client, observe_project, loop_template
):
    trace, _ = record(observe_project, "clickhouse")
    observe_project.deleted = True
    observe_project.save()
    response = auth_client.post(
        "/model-hub/eval-playground/",
        {"template_id": str(loop_template.id), "trace_id": str(trace.id), "model": ""},
        format="json",
    )
    assert response.status_code == 400
    assert "selected trace is unavailable" in json.dumps(response.data)


