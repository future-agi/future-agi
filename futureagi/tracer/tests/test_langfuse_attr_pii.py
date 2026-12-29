"""PII redaction of Langfuse attribute names and values across span ingest paths.

Exercises the real HTTP single-span
(``POST /tracer/observation-span/create_otel_span/``), bulk-create
(``POST /tracer/observation-span/bulk_create/``), and batch OTLP
(``trace_ingestion.bulk_create_observation_span_task``) ingestion paths with
stand-in Presidio engines matching realistic email and phone patterns.
"""

import concurrent.futures
import json
import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET, expected_id_token
from tracer.utils import pii_scrubber, trace_ingestion

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
BULK_INGEST = "/tracer/observation-span/bulk_create/"
EMAIL = "jane.doe@example.com"
EMAIL_2 = "john.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
FAIL_MARKER = "zq7-langfuse-key-scrub-fail"

# Matches emails including dots in local parts, mirroring Presidio's recognizer.
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class _InlinePool(concurrent.futures.Executor):
    """Run submitted tasks inline on the test thread inside the DB transaction."""

    def __init__(self, *_args, **_kwargs):
        pass

    def submit(self, fn, /, *args, **kwargs):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - handed to the caller
            future.set_exception(exc)
        return future


class _Captured(Exception):
    """Raised at the batch task's first write to capture converted spans."""


@pytest.fixture(autouse=True)
def _engines(monkeypatch):
    """Install stand-in Presidio engines running the real scrubber functions."""
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False

    def find(*, text, **_kwargs):
        if FAIL_MARKER in text:
            raise RuntimeError("synthetic analyzer failure")
        return [
            SimpleNamespace(
                entity_type="EMAIL_ADDRESS",
                start=hit.start(),
                end=hit.end(),
                score=1.0,
            )
            for hit in _EMAIL_PATTERN.finditer(text)
        ]

    def anonymize(*, text, **_kwargs):
        return SimpleNamespace(text=_EMAIL_PATTERN.sub(TOKEN, text))

    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})
    with override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET):
        yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


def _as_object(value):
    """Return *value*, or the JSON object/list it decodes from."""
    return json.loads(value) if isinstance(value, str) else value


def _project(organization, workspace, *, redaction: bool) -> Project:
    return Project.objects.create(
        name=f"pii-langfuse-attrs-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _post_span(
    trace_write_client,
    project: Project,
    mode: str,
    *,
    span_id: str,
    attributes: dict,
    resource_attributes: dict | None = None,
):
    res_attrs = resource_attributes if resource_attributes is not None else {}
    if mode == "bulk":
        trace = Trace.objects.create(project=project)
        row = {
            "id": span_id,
            "project": str(project.pk),
            "trace": str(trace.pk),
            "name": "chat",
            "observation_type": "llm",
            "span_attributes": attributes,
            "eval_attributes": dict(attributes),
            "resource_attributes": res_attrs,
        }
        return trace_write_client.post(
            BULK_INGEST, {"observation_spans": [row]}, format="json"
        )
    payload = {
        "trace_id": uuid.uuid4().hex,
        "span_id": span_id,
        "parent_id": None,
        "name": "chat",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": attributes,
        "resource": {"attributes": {"service.name": "svc", **res_attrs}},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }
    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        return trace_write_client.post(SINGLE_SPAN_INGEST, [payload], format="json")


def _batch_span(project: Project, attributes: dict, resource_attrs: dict) -> dict:
    return {
        "resource": {
            "attributes": {
                "project_name": project.name,
                "project_type": "observe",
                "service.name": "svc",
                **resource_attrs,
            }
        },
        "scope": {},
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "name": "chat",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": attributes,
        "events": [],
        "links": [],
        "dropped_events_count": 0,
        "dropped_links_count": 0,
        "status": "OK",
        "status_message": None,
        "parent_id": None,
        "project_name": project.name,
        "project_type": "observe",
        "project_version_name": None,
        "project_version_id": None,
        "latency": 1000,
        "eval_tags": None,
        "metadata": None,
        "session_name": None,
    }


def _run_batch_ingest(spans: list[dict], organization, user, workspace) -> list[dict]:
    captured: list[dict] = []

    def capture(parsed_data_list):
        captured.extend(parsed_data_list)
        raise _Captured

    task = trace_ingestion.bulk_create_observation_span_task
    with (
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
        mock.patch.object(
            trace_ingestion.payload_storage, "retrieve", return_value=b"x"
        ),
        mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
        mock.patch.object(trace_ingestion, "_parse_otel_request", return_value=spans),
        mock.patch.object(
            trace_ingestion, "_fetch_or_create_traces", side_effect=capture
        ),
        pytest.raises(_Captured),
    ):
        task._original_func(
            "payload:in",
            str(organization.id),
            str(user.id),
            str(workspace.id),
            "protobuf",
        )
    return captured


@pytest.mark.parametrize("mode", ["single", "bulk"])
@pytest.mark.parametrize("redaction", [True, False], ids=["redacting", "passthrough"])
def test_langfuse_attribute_key_names_with_pii_scrubbed_on_single_and_bulk(
    trace_write_client, organization, workspace, mode, redaction
):
    """PII in flat, mixed-case, colliding, and nested ``langfuse.*`` key names
    is scrubbed on both single and bulk paths for redacting projects while
    known Langfuse keys keep their exact names."""
    project = _project(organization, workspace, redaction=redaction)
    span_id = f"lf-keys-{uuid.uuid4().hex[:10]}"
    attributes = {
        "langfuse.observation.type": "generation",
        "langfuse.observation.model.name": "gpt-4o",
        "langfuse.observation.input": f"Ask {EMAIL}",
        f"langfuse.observation.metadata.{EMAIL}": f"first {EMAIL}",
        f"langfuse.observation.metadata.{EMAIL_2}": f"second {EMAIL_2}",
        f"langfuse.trace.metadata.{EMAIL}": "trace-meta",
        f"langfuse.custom.{EMAIL}": "custom-val",
        f"Langfuse.Observation.Metadata.{EMAIL}": "mixed-case",
        "langfuse": {EMAIL: f"nested {EMAIL}"},
    }
    resource_attrs = {f"langfuse.observation.metadata.{EMAIL}": f"res {EMAIL}"}

    response = _post_span(
        trace_write_client,
        project,
        mode,
        span_id=span_id,
        attributes=attributes,
        resource_attributes=resource_attrs,
    )
    expected_status = status.HTTP_200_OK if mode == "bulk" else status.HTTP_201_CREATED
    assert response.status_code == expected_status, response.content

    stored = ObservationSpan.no_workspace_objects.get(id=span_id)
    serialized = json.dumps(
        [stored.span_attributes, stored.eval_attributes, stored.resource_attributes],
        default=str,
    )

    if not redaction:
        assert EMAIL in serialized
        assert EMAIL_2 in serialized
        for attrs in (stored.span_attributes, stored.eval_attributes):
            assert attrs[f"langfuse.observation.metadata.{EMAIL}"] == f"first {EMAIL}"
            assert attrs["langfuse"] == {EMAIL: f"nested {EMAIL}"}
        assert (
            stored.resource_attributes[f"langfuse.observation.metadata.{EMAIL}"]
            == f"res {EMAIL}"
        )
        return

    assert EMAIL not in serialized
    assert EMAIL_2 not in serialized
    for attrs in (stored.span_attributes, stored.eval_attributes):
        assert attrs["langfuse.observation.type"] == "generation"
        assert attrs["langfuse.observation.model.name"] == "gpt-4o"
        assert attrs["langfuse.observation.input"] == f"Ask {TOKEN}"
        assert attrs[f"langfuse.observation.metadata.{TOKEN}"] == f"first {TOKEN}"
        assert attrs[f"langfuse.observation.metadata.{TOKEN}_2"] == f"second {TOKEN}"
        assert attrs[f"langfuse.trace.metadata.{TOKEN}"] == "trace-meta"
        assert attrs[f"langfuse.{TOKEN}"] == "custom-val"
        assert attrs[f"Langfuse.Observation.Metadata.{TOKEN}"] == "mixed-case"
        assert attrs["langfuse"] == {TOKEN: f"nested {TOKEN}"}
    assert (
        stored.resource_attributes[f"langfuse.observation.metadata.{TOKEN}"]
        == f"res {TOKEN}"
    )


@pytest.mark.parametrize("mode", ["single", "bulk"])
@pytest.mark.parametrize("redaction", [True, False], ids=["redacting", "passthrough"])
def test_langfuse_tags_user_id_and_trace_name_values_scrubbed_on_single_and_bulk(
    trace_write_client, organization, workspace, mode, redaction
):
    """``langfuse.trace.tags``, ``langfuse.trace.name``, ``trace.name``,
    ``user.id``, and ``langfuse.user.id`` (including mixed-case, nested, and
    resource attributes) are scrubbed on both single and bulk paths."""
    project = _project(organization, workspace, redaction=redaction)
    span_id = f"lf-vals-{uuid.uuid4().hex[:10]}"
    attributes = {
        "langfuse.observation.type": "generation",
        "langfuse.trace.tags": json.dumps(["prod", f"owner:{EMAIL}"]),
        "langfuse.trace.name": f"lf-trace {EMAIL}",
        "trace.name": f"raw-trace {EMAIL}",
        "Trace.Name": f"mixed-trace {EMAIL}",
        "trace": {"name": f"nested-trace {EMAIL}"},
        "user.id": EMAIL,
        "User.Id": EMAIL_2,
        "user": {"id": EMAIL},
        "langfuse.user.id": EMAIL,
        "Langfuse.User.Id": EMAIL_2,
    }
    resource_attrs = {
        "langfuse.trace.tags": [f"res-tag:{EMAIL}"],
        "trace.name": f"res-trace {EMAIL}",
        "user.id": EMAIL,
        "langfuse.user.id": EMAIL_2,
    }

    response = _post_span(
        trace_write_client,
        project,
        mode,
        span_id=span_id,
        attributes=attributes,
        resource_attributes=resource_attrs,
    )
    expected_status = status.HTTP_200_OK if mode == "bulk" else status.HTTP_201_CREATED
    assert response.status_code == expected_status, response.content

    stored = ObservationSpan.no_workspace_objects.get(id=span_id)
    serialized = json.dumps(
        [stored.span_attributes, stored.eval_attributes, stored.resource_attributes],
        default=str,
    )

    if not redaction:
        assert EMAIL in serialized
        assert EMAIL_2 in serialized
        for attrs in (stored.span_attributes, stored.eval_attributes):
            assert attrs["trace.name"] == f"raw-trace {EMAIL}"
            assert attrs["user.id"] == EMAIL
            assert attrs["langfuse.user.id"] == EMAIL
            assert _as_object(attrs["langfuse.trace.tags"]) == [
                "prod",
                f"owner:{EMAIL}",
            ]
        return

    keyed_1 = expected_id_token(project, EMAIL)
    keyed_2 = expected_id_token(project, EMAIL_2)
    assert EMAIL not in serialized
    assert EMAIL_2 not in serialized
    for attrs in (stored.span_attributes, stored.eval_attributes):
        assert _as_object(attrs["langfuse.trace.tags"]) == ["prod", f"owner:{TOKEN}"]
        assert attrs["langfuse.trace.name"] == f"lf-trace {TOKEN}"
        assert attrs["trace.name"] == f"raw-trace {TOKEN}"
        assert attrs["Trace.Name"] == f"mixed-trace {TOKEN}"
        assert attrs["trace"] == {"name": f"nested-trace {TOKEN}"}
        assert attrs["user.id"] == keyed_1
        assert attrs["User.Id"] == keyed_2
        assert attrs["user"] == {"id": keyed_1}
        assert attrs["langfuse.user.id"] == keyed_1
        assert attrs["Langfuse.User.Id"] == keyed_2
    assert stored.resource_attributes["langfuse.trace.tags"] == [f"res-tag:{TOKEN}"]
    assert stored.resource_attributes["trace.name"] == f"res-trace {TOKEN}"
    assert stored.resource_attributes["user.id"] == keyed_1
    assert stored.resource_attributes["langfuse.user.id"] == keyed_2


@pytest.mark.parametrize("redaction", [True, False], ids=["redacting", "passthrough"])
def test_langfuse_attr_names_and_values_scrubbed_on_batch_otlp_ingest(
    organization, user, workspace, redaction
):
    """Batch OTLP ingest scrubs ``trace.name``, Langfuse adapter metadata/tags/
    user ids, and unadapted mixed-case or nested ``langfuse.*`` keys/values."""
    project = _project(organization, workspace, redaction=redaction)
    adapted_span = _batch_span(
        project,
        attributes={
            "langfuse.observation.type": "generation",
            "langfuse.observation.model.name": "gpt-4o",
            f"langfuse.observation.metadata.{EMAIL}": f"meta {EMAIL}",
            "langfuse.trace.tags": json.dumps([f"tag:{EMAIL}"]),
            "langfuse.user.id": EMAIL,
            "trace.name": f"batch-trace {EMAIL}",
        },
        resource_attrs={},
    )
    unadapted_span = _batch_span(
        project,
        attributes={
            "fi.span.kind": "LLM",
            f"Langfuse.Observation.Metadata.{EMAIL}": f"mixed {EMAIL}",
            "Langfuse.Trace.Tags": [f"mixed-tag:{EMAIL}"],
            "Langfuse.Trace.Name": f"mixed-lf-trace {EMAIL}",
            "langfuse": {EMAIL: f"nested {EMAIL}"},
            "Trace.Name": f"upper-trace {EMAIL}",
            "User.Id": EMAIL_2,
        },
        resource_attrs={
            f"langfuse.observation.metadata.{EMAIL}": f"res {EMAIL}",
            "langfuse.trace.tags": [f"res-tag:{EMAIL}"],
            "trace.name": f"res-trace {EMAIL}",
            "user.id": EMAIL,
        },
    )

    parsed_adapted, parsed_unadapted = _run_batch_ingest(
        [adapted_span, unadapted_span], organization, user, workspace
    )
    row_a = parsed_adapted["observation_span"]
    row_u = parsed_unadapted["observation_span"]
    serialized = json.dumps(
        [
            row_a["span_attributes"],
            row_a["eval_attributes"],
            row_a.get("tags"),
            row_u["span_attributes"],
            row_u["eval_attributes"],
            row_u["resource_attributes"],
        ],
        default=str,
    )

    if not redaction:
        assert EMAIL in serialized
        assert EMAIL_2 in serialized
        assert row_a["span_attributes"]["trace.name"] == f"batch-trace {EMAIL}"
        assert (
            row_u["span_attributes"][f"Langfuse.Observation.Metadata.{EMAIL}"]
            == f"mixed {EMAIL}"
        )
        return

    keyed_1 = expected_id_token(project, EMAIL)
    keyed_2 = expected_id_token(project, EMAIL_2)
    assert EMAIL not in serialized
    assert EMAIL_2 not in serialized
    assert row_a["span_attributes"]["trace.name"] == f"batch-trace {TOKEN}"
    assert row_a["span_attributes"]["metadata"] == {TOKEN: f"meta {TOKEN}"}
    assert row_a["span_attributes"]["tag.tags"] == [f"tag:{TOKEN}"]
    assert row_a["span_attributes"]["user.id"] == keyed_1
    assert (
        row_u["span_attributes"][f"Langfuse.Observation.Metadata.{TOKEN}"]
        == f"mixed {TOKEN}"
    )
    assert row_u["span_attributes"]["Langfuse.Trace.Tags"] == [f"mixed-tag:{TOKEN}"]
    assert row_u["span_attributes"]["Langfuse.Trace.Name"] == f"mixed-lf-trace {TOKEN}"
    assert row_u["span_attributes"]["langfuse"] == {TOKEN: f"nested {TOKEN}"}
    assert row_u["span_attributes"]["Trace.Name"] == f"upper-trace {TOKEN}"
    assert row_u["span_attributes"]["User.Id"] == keyed_2
    assert (
        row_u["resource_attributes"][f"langfuse.observation.metadata.{TOKEN}"]
        == f"res {TOKEN}"
    )
    assert row_u["resource_attributes"]["langfuse.trace.tags"] == [f"res-tag:{TOKEN}"]
    assert row_u["resource_attributes"]["trace.name"] == f"res-trace {TOKEN}"
    assert row_u["resource_attributes"]["user.id"] == keyed_1


@pytest.mark.parametrize("mode", ["single", "bulk"])
def test_known_langfuse_keys_preserve_names_when_redacting(
    trace_write_client, organization, workspace, mode
):
    """Standard Langfuse schema keys keep their exact key names while redacting."""
    project = _project(organization, workspace, redaction=True)
    span_id = f"lf-known-{uuid.uuid4().hex[:10]}"
    known = {
        "langfuse.observation.type": "generation",
        "langfuse.observation.model.name": "gpt-4o",
        "langfuse.observation.model.parameters": json.dumps({"temperature": 0.2}),
        "langfuse.observation.input": json.dumps([{"role": "user", "content": "hi"}]),
        "langfuse.observation.output": json.dumps(
            {"role": "assistant", "content": "ok"}
        ),
        "langfuse.observation.metadata": json.dumps({"env": "prod"}),
        "langfuse.observation.metadata.env": "prod",
        "langfuse.observation.prompt.name": "welcome-prompt",
        "langfuse.observation.prompt.version": "v3",
        "langfuse.trace.tags": json.dumps(["prod", "v2"]),
        "langfuse.trace.name": "checkout-flow",
        "langfuse.user.id": "customer-42",
        "langfuse.session.id": "session-42",
        "langfuse.environment": "production",
    }

    response = _post_span(
        trace_write_client,
        project,
        mode,
        span_id=span_id,
        attributes=known,
    )
    expected_status = status.HTTP_200_OK if mode == "bulk" else status.HTTP_201_CREATED
    assert response.status_code == expected_status, response.content

    stored = ObservationSpan.no_workspace_objects.get(id=span_id)
    for key, expected_val in known.items():
        assert key in stored.span_attributes
        assert key in stored.eval_attributes
        if key in {
            "langfuse.observation.model.parameters",
            "langfuse.observation.input",
            "langfuse.observation.output",
            "langfuse.observation.metadata",
            "langfuse.trace.tags",
        }:
            assert _as_object(stored.span_attributes[key]) == _as_object(expected_val)
            assert _as_object(stored.eval_attributes[key]) == _as_object(expected_val)
        else:
            assert stored.span_attributes[key] == expected_val
            assert stored.eval_attributes[key] == expected_val


@pytest.mark.parametrize("mode", ["single", "bulk"])
def test_langfuse_key_scrub_failure_fails_closed_on_single_and_bulk(
    trace_write_client, organization, workspace, mode
):
    """An engine failure while scrubbing a ``langfuse.*`` key name stores nothing."""
    project = _project(organization, workspace, redaction=True)
    span_id = f"lf-fail-{uuid.uuid4().hex[:10]}"
    attributes = {
        "langfuse.observation.type": "span",
        f"langfuse.observation.metadata.{FAIL_MARKER}": "clean-value",
    }

    response = _post_span(
        trace_write_client,
        project,
        mode,
        span_id=span_id,
        attributes=attributes,
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not ObservationSpan.no_workspace_objects.filter(id=span_id).exists()
