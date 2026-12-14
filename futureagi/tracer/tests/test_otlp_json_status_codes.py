"""OTLP/JSON trace ingestion maps integer span status codes and ignores booleans."""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest import mock

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.utils import trace_ingestion
from tracer.utils.parsers import deserialize_trace_payload
from tracer.utils.trace_ingestion import _parse_otel_request, _parse_otlp_status_code


def _otlp_json_payload(
    spans: list[dict[str, Any]],
    *,
    project_name: str = "otlp-status-project",
) -> dict[str, Any]:
    return {
        "resource_spans": [
            {
                "resource": {
                    "attributes": [
                        {
                            "key": "project_name",
                            "value": {"string_value": project_name},
                        },
                        {
                            "key": "project_type",
                            "value": {"string_value": "observe"},
                        },
                    ]
                },
                "scope_spans": [{"scope": {}, "spans": spans}],
            }
        ]
    }


def _span_entry(
    *,
    trace_id: str,
    span_id: str,
    name: str,
    status_code: Any,
    status_message: str | None = None,
) -> dict[str, Any]:
    status_payload: dict[str, Any] = {"code": status_code}
    if status_message is not None:
        status_payload["message"] = status_message
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "name": name,
        "start_time_unix_nano": 1_700_000_000_000_000_000,
        "end_time_unix_nano": 1_700_000_001_000_000_000,
        "attributes": [],
        "status": status_payload,
    }


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0, "UNSET"),
        (1, "OK"),
        (2, "ERROR"),
    ],
)
def test_parse_otel_request_maps_integer_status_codes(code: int, expected: str):
    payload = _otlp_json_payload(
        [
            _span_entry(
                trace_id="0123456789abcdef0123456789abcdef",
                span_id="0000000000000001",
                name="int-status-span",
                status_code=code,
                status_message="status detail",
            )
        ]
    )
    raw = json.dumps(payload).encode("utf-8")
    parsed = _parse_otel_request(deserialize_trace_payload(raw, "json"))

    assert len(parsed) == 1
    assert parsed[0]["status"] == expected
    assert parsed[0]["status_message"] == "status detail"


@pytest.mark.parametrize("code", [True, False])
def test_parse_otel_request_ignores_boolean_status_codes(code: bool):
    payload = _otlp_json_payload(
        [
            _span_entry(
                trace_id="0123456789abcdef0123456789abcdef",
                span_id="0000000000000002",
                name="bool-status-span",
                status_code=code,
            )
        ]
    )
    raw = json.dumps(payload).encode("utf-8")
    parsed = _parse_otel_request(deserialize_trace_payload(raw, "json"))

    assert len(parsed) == 1
    assert parsed[0]["status"] == "UNSET"
    assert _parse_otlp_status_code(code) == "UNSET"
    assert _parse_otlp_status_code(1) == "OK"
    assert _parse_otlp_status_code(2) == "ERROR"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("STATUS_CODE_UNSET", "UNSET"),
        ("STATUS_CODE_OK", "OK"),
        ("STATUS_CODE_ERROR", "ERROR"),
    ],
)
def test_parse_otel_request_preserves_string_status_codes(code: str, expected: str):
    payload = _otlp_json_payload(
        [
            _span_entry(
                trace_id="0123456789abcdef0123456789abcdef",
                span_id="0000000000000003",
                name="string-status-span",
                status_code=code,
            )
        ]
    )
    raw = json.dumps(payload).encode("utf-8")
    parsed = _parse_otel_request(deserialize_trace_payload(raw, "json"))

    assert len(parsed) == 1
    assert parsed[0]["status"] == expected


@pytest.mark.parametrize(
    "code",
    [-1, 3, 2.0, "2", "UNKNOWN", None, {"code": 2}, [2]],
)
def test_parse_otel_request_defaults_unsupported_status_codes_to_unset(code: Any):
    payload = _otlp_json_payload(
        [
            _span_entry(
                trace_id="0123456789abcdef0123456789abcdef",
                span_id="0000000000000004",
                name="unsupported-status-span",
                status_code=code,
            )
        ]
    )
    raw = json.dumps(payload).encode("utf-8")
    parsed = _parse_otel_request(deserialize_trace_payload(raw, "json"))

    assert len(parsed) == 1
    assert parsed[0]["status"] == "UNSET"


@pytest.mark.django_db
def test_bulk_json_ingest_persists_integer_status_codes_and_ignores_booleans(
    organization, workspace, user, monkeypatch
):
    project = Project.objects.create(
        name=f"otlp-int-status-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": False},
    )
    trace_id = uuid.uuid4().hex
    cases = [
        (uuid.uuid4().hex[:16], 0, "UNSET", None),
        (uuid.uuid4().hex[:16], 1, "OK", None),
        (uuid.uuid4().hex[:16], 2, "ERROR", "downstream timeout"),
        (uuid.uuid4().hex[:16], True, "UNSET", None),
        (uuid.uuid4().hex[:16], False, "UNSET", None),
    ]
    spans = [
        _span_entry(
            trace_id=trace_id,
            span_id=span_id,
            name=f"span-{span_id}",
            status_code=code,
            status_message=message,
        )
        for span_id, code, _, message in cases
    ]
    payload = _otlp_json_payload(spans, project_name=project.name)
    payload_bytes = json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda _: payload_bytes
    )
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())

    trace_ingestion.bulk_create_observation_span_task._original_func(
        "otlp-json-int-status",
        str(organization.pk),
        str(user.pk),
        str(workspace.pk),
        "json",
    )

    stored = {
        row.id: (row.status, row.status_message)
        for row in ObservationSpan.no_workspace_objects.filter(project=project)
    }
    assert stored == {
        span_id: (expected_status, expected_message)
        for span_id, _, expected_status, expected_message in cases
    }
