"""Recording gate tests for GET /tracer/observation-span/get_evaluation_details/."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerTask,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    evidence_execute_for,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    SIMULATION_RUN_ID_KEY,
)
from tracer.tests._ch_seed import (
    _ensure_ch_eval_logger_table,
    _get_ch_client,
    seed_ch_spans,
    truncate_ch_eval_logger,
)
from tracer.tests.test_simulation_call_recordings import (
    ALL_URLS,
    CALL_URL,
    _call_with_own_urls,
    linked_attributes,
    span_row,
)

pytestmark = pytest.mark.django_db

DOCS_URL = "https://docs.example.test/eval-guide"
WITHHELD_URLS = (CALL_URL, *ALL_URLS, DOCS_URL)


@pytest.fixture
def eval_detail_context(organization, workspace):
    project = Project.objects.create(
        name=f"Eval Recording Gate Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    template = EvalTemplate.objects.create(
        name=f"eval-gate-tpl-{uuid.uuid4().hex[:8]}",
        description="Eval gate template",
        organization=organization,
        workspace=workspace,
        config={"output": "score"},
    )
    config = CustomEvalConfig.objects.create(
        name="Eval Gate Config",
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    return project, config


def _eval_row(trace_id: str, *, eval_logger_id: str | None = None, error: bool = False):
    analysis = {
        "input_1": [
            {
                "unit_key": "s1",
                "orgSen": {"text": f"Heard {RECORDING_URL} then silence"},
                "reason": f"Compare with {DOCS_URL} and {CALL_URL}",
            }
        ]
    }
    input_data = {
        "recording_url": RECORDING_URL,
        "audio_url": STEREO_URL,
        "transcript": f"Caller spoke at {CALL_URL}; kept text",
        "reference": DOCS_URL,
    }
    return {
        "id": eval_logger_id or str(uuid.uuid4()),
        "trace_id": trace_id,
        "output_bool": None if error else 1,
        "output_float": None if error else 0.5,
        "output_str_list": [],
        "output_str": "ERROR" if error else None,
        "eval_explanation": (
            None if error else f"Heard {RECORDING_URL} then silence (see {DOCS_URL})"
        ),
        "error": 1 if error else 0,
        "error_message": (
            f"Could not score {RECORDING_URL} timed out ({DOCS_URL})" if error else None
        ),
        "output_metadata": {
            "error_analysis": analysis,
            "selected_input_key": "output",
            "input_data": input_data,
            "input_types": {"output": "text"},
        },
    }


def _request_eval_detail(
    auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
):
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(evidence_rows),
    )
    with patch(
        "tracer.views.observation_span.V2AnalyticsQueryService"
    ) as analytics_cls:
        analytics_cls.return_value.get_eval_detail_ch.return_value = ch_row
        return auth_client.get(
            "/tracer/observation-span/get_evaluation_details/",
            {
                "observation_span_id": span_id,
                "custom_eval_config_id": str(config.id),
            },
        )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_eval_details_withholds_recordings_and_urls_for_not_served_trace(
    auth_client, organization, workspace, eval_detail_context, monkeypatch, level
):
    _, config = eval_detail_context
    call = _call_with_own_urls(organization, workspace, level)
    trace_id = str(uuid.uuid4())
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    eval_logger_id = uuid.uuid4()
    ErrorLocalizerTask.no_workspace_objects.create(
        source=ErrorLocalizerSource.OBSERVE,
        source_id=eval_logger_id,
        organization=organization,
        status="completed",
        error_message=f"Localized from {RECORDING_URL}",
    )

    ch_row = _eval_row(trace_id, eval_logger_id=str(eval_logger_id))
    evidence_rows = {trace_id: [(linked_attributes(call.id), {})]}
    response = _request_eval_detail(
        auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    dumped = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in dumped
    assert "://" not in dumped
    assert "recording_url" not in result["input_data"]
    assert "audio_url" not in result["input_data"]
    assert "then silence" in result["explanation"]
    assert "kept text" in result["input_data"]["transcript"]
    assert result["score"] == 1


def test_eval_details_serves_fields_unchanged_for_served_trace(
    auth_client, organization, workspace, eval_detail_context, monkeypatch
):
    _, config = eval_detail_context
    call = _call_with_own_urls(organization, workspace, "full")
    trace_id = str(uuid.uuid4())
    span_id = f"span-{uuid.uuid4().hex[:12]}"

    ch_row = _eval_row(trace_id)
    evidence_rows = {trace_id: [(linked_attributes(call.id), {})]}
    response = _request_eval_detail(
        auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert RECORDING_URL in result["explanation"]
    assert DOCS_URL in result["explanation"]
    assert result["input_data"]["recording_url"] == RECORDING_URL
    assert result["input_data"]["audio_url"] == STEREO_URL
    assert RECORDING_URL in result["error_analysis"]["input_1"][0]["orgSen"]["text"]


def test_eval_details_withholds_when_unserved_stored_row_carries_resource_mark(
    auth_client, organization, workspace, eval_detail_context, monkeypatch
):
    _, config = eval_detail_context
    trace_id = str(uuid.uuid4())
    span_id = f"span-{uuid.uuid4().hex[:12]}"

    unserved_resource = {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
    }
    ch_row = _eval_row(trace_id, error=True)
    evidence_rows = {trace_id: [({}, {}), ({}, {}, unserved_resource)]}
    response = _request_eval_detail(
        auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    dumped = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in dumped
    assert "://" not in dumped
    assert result["error"] is True
    assert "timed out" in result["explanation"]


def test_eval_details_withholds_when_pg_trace_row_metadata_links_not_served_call(
    auth_client, organization, workspace, eval_detail_context, monkeypatch
):
    project, config = eval_detail_context
    call = _call_with_own_urls(organization, workspace, "traces")
    trace = Trace.objects.create(
        project=project,
        name="PG Metadata Linked Trace",
        metadata={SIMULATION_MARK_KEY: str(call.id), "recording_url": RECORDING_URL},
    )
    span_id = f"span-{uuid.uuid4().hex[:12]}"

    ch_row = _eval_row(str(trace.id))
    evidence_rows = {str(trace.id): [({}, {})]}
    response = _request_eval_detail(
        auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    dumped = json.dumps(result, default=str)
    assert "://" not in dumped
    assert RECORDING_URL not in dumped


def test_eval_details_withholds_when_pg_only_sibling_span_carries_mark(
    auth_client, eval_detail_context, monkeypatch
):
    project, config = eval_detail_context
    trace = Trace.objects.create(project=project, name="PG Sibling Mark Trace")
    ObservationSpan.objects.create(
        id=f"pg-sibling-{uuid.uuid4().hex[:10]}",
        project=project,
        trace=trace,
        name="PG-only marked sibling",
        observation_type="tool",
        start_time=timezone.now() - timedelta(seconds=2),
        end_time=timezone.now(),
        resource_attributes={
            RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
            SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
        },
    )
    span_id = f"span-{uuid.uuid4().hex[:12]}"

    ch_row = _eval_row(str(trace.id))
    evidence_rows = {str(trace.id): [({}, {})]}
    response = _request_eval_detail(
        auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert "://" not in json.dumps(result, default=str)
    assert "then silence" in result["explanation"]


def test_eval_details_fails_closed_on_evidence_or_lookup_failure(
    auth_client, eval_detail_context, monkeypatch
):
    _, config = eval_detail_context
    trace_id = str(uuid.uuid4())
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    ch_row = _eval_row(trace_id)

    def failing_evidence(sql, params, settings, timeout_ms):
        raise simulation_recordings.TraceEvidenceUnavailable("store read failed")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", failing_evidence)
    with patch(
        "tracer.views.observation_span.V2AnalyticsQueryService"
    ) as analytics_cls:
        analytics_cls.return_value.get_eval_detail_ch.return_value = ch_row
        response = auth_client.get(
            "/tracer/observation-span/get_evaluation_details/",
            {
                "observation_span_id": span_id,
                "custom_eval_config_id": str(config.id),
            },
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    dumped = json.dumps(response.json(), default=str)
    assert RECORDING_URL not in dumped
    assert "store read failed" not in dumped

    response_missing = _request_eval_detail(
        auth_client, config, span_id, ch_row, {}, monkeypatch
    )
    assert response_missing.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert RECORDING_URL not in json.dumps(response_missing.json(), default=str)

    row_without_trace = {k: v for k, v in ch_row.items() if k != "trace_id"}
    response_no_trace = _request_eval_detail(
        auth_client,
        config,
        span_id,
        row_without_trace,
        {trace_id: [({}, {})]},
        monkeypatch,
    )
    assert response_no_trace.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert RECORDING_URL not in json.dumps(response_no_trace.json(), default=str)


@pytest.mark.integration
def test_eval_details_gates_live_clickhouse_unserved_span_version(
    auth_client, eval_detail_context
):
    project, config = eval_detail_context
    trace_id = str(uuid.uuid4())
    span_id = f"live-span-{uuid.uuid4().hex[:12]}"
    eval_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    earlier_marked = {
        **span_row(project, {}, span_id=span_id, trace_id=trace_id),
        "resource_attributes": {
            RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
            SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
        },
        "created_at": now - timedelta(seconds=5),
    }
    latest_clean = {
        **span_row(project, {}, span_id=span_id, trace_id=trace_id),
        "resource_attributes": {},
        "created_at": now,
    }
    sample = _eval_row(trace_id, eval_logger_id=eval_id)
    truncate_ch_eval_logger()
    with _get_ch_client() as client:
        client.command("SYSTEM STOP MERGES spans")
    try:
        seed_ch_spans([earlier_marked], version_from_created_at=True)
        seed_ch_spans([latest_clean], version_from_created_at=True)
        with _get_ch_client() as client:
            _ensure_ch_eval_logger_table(client)
            client.insert(
                "tracer_eval_logger",
                [
                    [
                        eval_id,
                        trace_id,
                        span_id,
                        str(config.id),
                        "span",
                        1,
                        sample["eval_explanation"],
                        json.dumps(sample["output_metadata"]),
                        now,
                        now,
                        1,
                    ]
                ],
                column_names=[
                    "id",
                    "trace_id",
                    "observation_span_id",
                    "custom_eval_config_id",
                    "target_type",
                    "output_bool",
                    "eval_explanation",
                    "output_metadata",
                    "created_at",
                    "updated_at",
                    "_peerdb_version",
                ],
            )
        response = auth_client.get(
            "/tracer/observation-span/get_evaluation_details/",
            {
                "observation_span_id": span_id,
                "custom_eval_config_id": str(config.id),
            },
        )
    finally:
        with _get_ch_client() as client:
            client.command("SYSTEM START MERGES spans")
        truncate_ch_eval_logger()

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    dumped = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in dumped
    assert "://" not in dumped
    assert "recording_url" not in result["input_data"]
    assert "then silence" in result["explanation"]


def test_eval_details_serves_strict_mode_when_pg_sibling_rows_exceed_cap(
    auth_client, eval_detail_context, monkeypatch
):
    """Over the PostgreSQL sibling-span bound, the payload is served in strict
    mode, as the evidence read serves a trace over its own bound."""
    from tracer.views.observation_span import ObservationSpanView

    project, config = eval_detail_context
    trace = Trace.objects.create(project=project, name="PG Sibling Cap Trace")
    for idx in range(2):
        ObservationSpan.objects.create(
            id=f"pg-cap-{idx}-{uuid.uuid4().hex[:10]}",
            project=project,
            trace=trace,
            name=f"PG sibling {idx}",
            observation_type="tool",
            start_time=timezone.now() - timedelta(seconds=2),
            end_time=timezone.now(),
            span_attributes={},
        )
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    ch_row = _eval_row(str(trace.id))
    evidence_rows = {str(trace.id): [({}, {})]}
    monkeypatch.setattr(ObservationSpanView, "_EVAL_DETAIL_PG_SPAN_CAP", 1)

    response = _request_eval_detail(
        auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    dumped = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in dumped
    assert "://" not in dumped
    assert "recording_url" not in result["input_data"]
    assert "audio_url" not in result["input_data"]
    assert "then silence" in result["explanation"]
    assert result["score"] == 1


@pytest.mark.parametrize("with_trace_id", [True, False])
def test_eval_details_timed_out_span_lookup_returns_sanitized_503(
    auth_client, eval_detail_context, monkeypatch, with_trace_id
):
    """Both ObservationSpan reads (the trace_id fallback and the sibling scan)
    run under the recording lookups' statement timeout; one that runs past it
    is answered with the sanitized 503."""
    from django.db import connection

    from simulate.utils import recording_visibility

    project, config = eval_detail_context
    trace = Trace.objects.create(project=project, name="PG Slow Sibling Trace")
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    # A stored span the trace_id fallback finds when it is not cut short, so
    # only the timeout turns either read into a 503.
    ObservationSpan.objects.create(
        id=span_id,
        project=project,
        trace=trace,
        name="Evaluated span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=2),
        end_time=timezone.now(),
        span_attributes={},
    )
    ch_row = _eval_row(str(trace.id))
    if not with_trace_id:
        ch_row = {k: v for k, v in ch_row.items() if k != "trace_id"}
    evidence_rows = {str(trace.id): [({}, {})]}

    def slowed(sql):
        if '"tracer_observation_span"' not in sql:
            return False
        sibling_scan = '"span_attributes"' in sql
        # With a trace_id only the sibling scan runs; without one, slow the
        # trace_id fallback alone.
        return sibling_scan if with_trace_id else not sibling_scan

    def outlast_the_timeout(execute, sql, params, many, context):
        if slowed(sql):
            sql = f"SELECT slow.* FROM ({sql}) AS slow, pg_sleep(5)"
        return execute(sql, params, many, context)

    monkeypatch.setattr(recording_visibility, "RECORDING_LOOKUP_TIMEOUT_MS", 300)
    with connection.execute_wrapper(outlast_the_timeout):
        response = _request_eval_detail(
            auth_client, config, span_id, ch_row, evidence_rows, monkeypatch
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json().get("code") == "service_unavailable"
    body = response.content.decode()
    assert RECORDING_URL not in body
    assert "://" not in body
    assert "statement timeout" not in body
