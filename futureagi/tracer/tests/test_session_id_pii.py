"""PII redaction for span session.id across OTLP single, bulk, batch, and list paths."""

from __future__ import annotations

import concurrent.futures
import json
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from django.utils import timezone
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET, expected_id_token
from tracer.utils import pii_scrubber

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
BULK_INGEST = "/tracer/observation-span/bulk_create/"
SESSION_LIST = "/tracer/trace-session/list_sessions/"

EMAIL = "jane.doe@example.com"
EMAIL_2 = "john.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text: str, *, strict: bool = False) -> str:
    """Stand-in string scrubber: each email becomes its plain token."""
    return _EMAIL_PATTERN.sub(TOKEN, text)


def _find(*, text: str, **_kwargs) -> list[SimpleNamespace]:
    """Stand-in analyzer used by id scrubbing: each email is one hit."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


def _anonymize(*, text: str, **_kwargs) -> SimpleNamespace:
    return SimpleNamespace(text=_EMAIL_PATTERN.sub(TOKEN, text))


class _InlinePool(concurrent.futures.Executor):
    """Run ThreadPoolExecutor work on the test thread inside the DB transaction."""

    def __init__(self, *_args, **_kwargs):
        pass

    def submit(self, fn, /, *args, **kwargs):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - handed to the caller
            future.set_exception(exc)
        return future


@pytest.fixture(autouse=True)
def _engines():
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=_anonymize)
    with (
        override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET),
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(pii_scrubber, "_anonymizer", anonymizer),
        mock.patch.object(pii_scrubber, "_get_operator_config", return_value={}),
        mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=_scrub),
    ):
        yield


def _project(organization, workspace, *, redaction: bool) -> Project:
    return Project.objects.create(
        name=f"pii-session-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _recent_ns(offset_seconds: int = 0) -> tuple[int, int]:
    start = timezone.now() - timedelta(seconds=60 - offset_seconds)
    start_ns = int(start.timestamp() * 1_000_000_000)
    return start_ns, start_ns + 1_000_000_000


def _otel_span(
    project: Project,
    *,
    span_id: str,
    attributes: dict,
    trace_id: str | None = None,
    scope: dict | None = None,
    offset_seconds: int = 0,
) -> dict:
    start_ns, end_ns = _recent_ns(offset_seconds)
    payload: dict = {
        "trace_id": trace_id or uuid.uuid4().hex,
        "span_id": span_id,
        "parent_id": None,
        "name": "root",
        "start_time": start_ns,
        "end_time": end_ns,
        "attributes": {"fi.span.kind": "LLM", "input.value": "hello", **attributes},
        "resource": {"attributes": {"service.name": "svc"}},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }
    if scope is not None:
        payload["scope"] = scope
    return payload


def _protobuf_payload(project: Project, entries: list[dict]) -> bytes:
    request = ExportTraceServiceRequest()
    resource = request.resource_spans.add()
    attrs = resource.resource.attributes
    attrs.add(key="project_name").value.string_value = project.name
    attrs.add(key="project_type").value.string_value = "observe"
    scope_spans = resource.scope_spans.add()
    for index, entry in enumerate(entries):
        start_ns, end_ns = _recent_ns(index)
        trace_id: uuid.UUID = entry["trace_id"]
        span_hex: str = entry["span_id"]
        span = scope_spans.spans.add(
            trace_id=trace_id.bytes,
            span_id=bytes.fromhex(span_hex),
            name=entry.get("name", "batch-span"),
            start_time_unix_nano=start_ns,
            end_time_unix_nano=end_ns,
        )
        if "langfuse.observation.type" not in entry["attributes"]:
            span.attributes.add(key="fi.span.kind").value.string_value = "LLM"
        span.attributes.add(key="input.value").value.string_value = "hello"
        for key, value in entry["attributes"].items():
            span.attributes.add(key=key).value.string_value = value
    return request.SerializeToString()


def _session_drops(logs: list[dict], project: Project) -> list[dict]:
    return [
        entry
        for entry in logs
        if entry["event"] == "span_session_dropped"
        and entry.get("project_id") == str(project.pk)
    ]


# ---------------------------------------------------------------------------
# Path 1: OTLP single-span HTTP endpoint (/tracer/observation-span/create_otel_span/)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Path 2: Bulk span create HTTP endpoint (POST /tracer/observation-span/bulk_create/)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("redaction", [True, False])
def test_bulk_create_endpoint_tokenizes_session_id_and_aliases(
    auth_client, organization, workspace, redaction
):
    """Bulk create applies the same keyed token rule to session.id and its
    aliases across span_attributes and eval_attributes."""
    project = _project(organization, workspace, redaction=redaction)
    trace = Trace.objects.create(project=project, name="bulk-session-trace")
    attrs_a = {
        "session.id": f"session:{EMAIL}",
        "user.id": f"user:{EMAIL}",
        "llm.model_name": "gpt-4o",
    }
    attrs_b = {
        "session.id": f"session:{EMAIL_2}",
        "gen_ai.conversation.id": f"conv:{EMAIL}",
        "langfuse.session.id": f"lf:{EMAIL_2}",
    }
    rows = [
        {
            "id": "bulk-sess-1",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-1",
            "observation_type": "llm",
            "span_attributes": dict(attrs_a),
            "eval_attributes": dict(attrs_a),
        },
        {
            "id": "bulk-sess-2",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-2",
            "observation_type": "llm",
            "span_attributes": dict(attrs_a),
            "eval_attributes": dict(attrs_a),
        },
        {
            "id": "bulk-sess-3",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-3",
            "observation_type": "llm",
            "span_attributes": dict(attrs_b),
            "eval_attributes": dict(attrs_b),
        },
    ]

    response = auth_client.post(BULK_INGEST, {"observation_spans": rows}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    val_1 = expected_id_token(project, EMAIL) if redaction else EMAIL
    val_2 = expected_id_token(project, EMAIL_2) if redaction else EMAIL_2

    s1 = ObservationSpan.no_workspace_objects.get(pk="bulk-sess-1")
    s2 = ObservationSpan.no_workspace_objects.get(pk="bulk-sess-2")
    s3 = ObservationSpan.no_workspace_objects.get(pk="bulk-sess-3")
    for span in (s1, s2):
        for attrs in (span.span_attributes, span.eval_attributes):
            assert attrs["session.id"] == f"session:{val_1}"
            assert attrs["user.id"] == f"user:{val_1}"
    assert s1.span_attributes["session.id"] == s2.span_attributes["session.id"]
    for attrs in (s3.span_attributes, s3.eval_attributes):
        assert attrs["session.id"] == f"session:{val_2}"
        assert attrs["gen_ai.conversation.id"] == f"conv:{val_1}"
        assert attrs["langfuse.session.id"] == f"lf:{val_2}"
    if redaction:
        dump = json.dumps(
            [
                s1.span_attributes,
                s1.eval_attributes,
                s2.span_attributes,
                s2.eval_attributes,
                s3.span_attributes,
                s3.eval_attributes,
            ],
            default=str,
        )
        assert EMAIL not in dump
        assert EMAIL_2 not in dump


@override_settings(ID_TOKEN_SECRET="")
def test_bulk_create_endpoint_plain_mode_replaces_session_id_with_plain_token(
    auth_client, organization, workspace
):
    project = _project(organization, workspace, redaction=True)
    trace = Trace.objects.create(project=project, name="bulk-plain-session")
    rows = [
        {
            "id": "bulk-plain-1",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-1",
            "observation_type": "llm",
            "span_attributes": {"session.id": EMAIL},
            "eval_attributes": {"session.id": EMAIL},
        },
        {
            "id": "bulk-plain-2",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "turn-2",
            "observation_type": "llm",
            "span_attributes": {"session.id": "conv-42"},
            "eval_attributes": {"session.id": "conv-42"},
        },
    ]

    response = auth_client.post(BULK_INGEST, {"observation_spans": rows}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    s1 = ObservationSpan.no_workspace_objects.get(pk="bulk-plain-1")
    s2 = ObservationSpan.no_workspace_objects.get(pk="bulk-plain-2")
    assert s1.span_attributes["session.id"] == TOKEN
    assert s1.eval_attributes["session.id"] == TOKEN
    assert s2.span_attributes["session.id"] == "conv-42"
    assert s2.eval_attributes["session.id"] == "conv-42"


# ---------------------------------------------------------------------------
# Path 3: OTLP batch ingestion task (trace_ingestion.bulk_create_observation_span_task)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Path 4: Session list HTTP endpoint (GET /tracer/trace-session/list_sessions/)
# ---------------------------------------------------------------------------


