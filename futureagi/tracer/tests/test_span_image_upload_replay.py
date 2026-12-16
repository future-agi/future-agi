import base64
import json
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.utils import timezone
from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace
from tfc.utils import storage
from tfc.utils.payload_storage import payload_storage
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils import otel
from tracer.utils.trace_ingestion import (
    _parse_otel_request,
    bulk_create_observation_span_task,
)

ORG_ID = "org-synthetic"
WORKSPACE_ID = "00000000-0000-0000-0000-0000000000b1"
PROJECT_ID = "00000000-0000-0000-0000-0000000000a1"
OTHER_PROJECT_ID = "00000000-0000-0000-0000-0000000000a2"
TRACE_ID = "01" * 16
OTHER_TRACE_ID = "02" * 16
SPAN_ID = "01" * 8
OTHER_SPAN_ID = "02" * 8
IMAGE_KEYS = (
    "gen_ai.input.messages.0.message_content.image",
    "gen_ai.input.messages.1.message_content.image",
)


@pytest.fixture
def trace_uploads(monkeypatch):
    emitted = []
    storage_client = Mock()
    monkeypatch.setattr(storage, "get_storage_client", lambda: storage_client)
    monkeypatch.setattr(storage, "ensure_bucket", lambda *_: None)
    monkeypatch.setattr(storage, "UPLOAD_BUCKET_NAME", "synthetic-images")
    monkeypatch.setattr(
        storage,
        "get_object_url",
        lambda bucket, key: f"https://{bucket}.s3.amazonaws.com/{key}",
    )
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    def event_ids():
        images = [
            event
            for event in emitted
            if (event.properties or {}).get("source") == "trace_image"
        ]
        assert storage_client.put_object.call_count == len(images)
        assert all(event.amount > 0 for event in images)
        return [event.event_id for event in images]

    return event_ids


def _span_with_images(span_id=SPAN_ID, trace_id=TRACE_ID, *, project_name="synthetic"):
    buffer = BytesIO()
    Image.new("RGB", (1, 1), "red").save(buffer, format="PNG")
    image = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {
        "span_id": span_id,
        "trace_id": trace_id,
        "project_name": project_name,
        "project_type": "observe",
        "attributes": {**dict.fromkeys(IMAGE_KEYS, image), "gen_ai.cost.total": 2.0},
    }


def test_span_redelivery_reuses_each_image_slot_event_across_conversion_paths(
    monkeypatch, trace_uploads
):
    project = SimpleNamespace(id=PROJECT_ID, workspace_id=WORKSPACE_ID)
    monkeypatch.setattr(otel, "get_or_create_project", lambda *_: project)
    monkeypatch.setattr(otel, "get_or_create_project_version", lambda **_: None)

    def bulk_convert(span, project_id=PROJECT_ID):
        result = otel._convert_single_span(
            span,
            {
                (span["project_name"], ORG_ID, "observe"): SimpleNamespace(
                    id=project_id,
                    workspace_id=WORKSPACE_ID,
                )
            },
            {},
            ORG_ID,
        )
        attrs = result["observation_span"]["span_attributes"]
        assert all(
            attrs[key].startswith("https://synthetic-images.") for key in IMAGE_KEYS
        )

    otel.convert_otel_span_to_observation_span(
        _span_with_images(), organization_id=ORG_ID
    )
    bulk_convert(_span_with_images())
    first, retry = trace_uploads()[:2], trace_uploads()[2:]
    assert len(set(first)) == 2
    assert retry == first

    bulk_convert(_span_with_images(span_id=OTHER_SPAN_ID))
    bulk_convert(_span_with_images(trace_id=OTHER_TRACE_ID))
    bulk_convert(
        _span_with_images(project_name="synthetic-other"), project_id=OTHER_PROJECT_ID
    )
    assert len(set(trace_uploads())) == 8


def test_span_redelivery_reuses_image_events_for_equivalent_trace_id_encodings(
    monkeypatch, trace_uploads
):
    project = SimpleNamespace(id=PROJECT_ID, workspace_id=WORKSPACE_ID)
    monkeypatch.setattr(otel, "get_or_create_project_version", lambda **_: None)

    def otlp_attributes(values):
        return [
            {"key": key, "value": {"string_value": value}}
            for key, value in values.items()
        ]

    trace_id = UUID("abcdef01-0000-0000-0000-0000000000a1")
    resource = {
        "attributes": otlp_attributes(
            {"project_name": "synthetic", "project_type": "observe"}
        )
    }
    wire_ids = (base64.b64encode(trace_id.bytes).decode("ascii"), trace_id.hex.upper())
    for wire_id in wire_ids:
        wire_span = _span_with_images(trace_id=wire_id)
        wire_span["attributes"] = otlp_attributes(
            {key: wire_span["attributes"][key] for key in IMAGE_KEYS}
        )
        parsed = _parse_otel_request(
            {
                "resource_spans": [
                    {"resource": resource, "scope_spans": [{"spans": [wire_span]}]}
                ]
            }
        )
        (result,) = otel.bulk_convert_otel_spans_to_observation_spans(
            parsed, ORG_ID, projects={("synthetic", ORG_ID, "observe"): project}
        )
        assert UUID(result["trace"]) == trace_id

    ids = trace_uploads()
    assert len(ids) == 4
    assert ids[:2] == ids[2:]
    assert len(set(ids)) == 2


def test_rest_image_events_distinguish_case_sensitive_span_ids(
    monkeypatch, trace_uploads
):
    project = SimpleNamespace(id=PROJECT_ID, workspace_id=WORKSPACE_ID)
    monkeypatch.setattr(otel, "get_or_create_project", lambda *_: project)
    monkeypatch.setattr(otel, "get_or_create_project_version", lambda **_: None)
    for span_id in ("Span-Synthetic", "span-synthetic"):
        otel.convert_otel_span_to_observation_span(
            _span_with_images(span_id=span_id), organization_id=ORG_ID
        )
    assert len(set(trace_uploads())) == 4


def test_span_without_an_id_still_records_each_image_upload(trace_uploads):
    project = SimpleNamespace(id=PROJECT_ID, workspace_id=WORKSPACE_ID)
    projects = {("synthetic", ORG_ID, "observe"): project}
    for _ in range(2):
        otel._convert_single_span(_span_with_images(span_id=None), projects, {}, ORG_ID)
    ids = trace_uploads()
    assert len(set(ids)) == 4
    assert all(UUID(event_id).version == 4 for event_id in ids)


def _rest_image_batch():
    trace_id = uuid4()
    project_name = f"synthetic-image-replay-{trace_id.hex}"
    root_id, child_id = f"root-{trace_id.hex}", f"child-{trace_id.hex}"
    start_time = int(timezone.now().timestamp() * 1_000_000_000)
    root = {
        "span_id": root_id,
        "trace_id": str(trace_id),
        "project_name": project_name,
        "project_type": "observe",
        "name": "synthetic root",
        "start_time": start_time,
        "end_time": start_time + 100_000_000,
        "attributes": {"fi.span.kind": "CHAIN"},
    }
    child = {
        **root,
        "span_id": child_id,
        "parent_id": root_id,
        "name": "synthetic child with an image",
        "attributes": {
            "fi.span.kind": "LLM",
            IMAGE_KEYS[0]: _span_with_images()["attributes"][IMAGE_KEYS[0]],
        },
    }
    return root, child


@contextmanager
def _refuse_child_insert(child_id):
    # The route uses another connection; both the test rows and the trigger
    # must be committed before posting. Only this test's child is refused.
    with connection.cursor() as cursor:
        cursor.execute("""
            CREATE FUNCTION refuse_synthetic_image_child() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'synthetic child insert temporarily refused'
                    USING ERRCODE = '08006';
            END;
            $$
        """)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TRIGGER refuse_synthetic_image_child
                BEFORE INSERT ON tracer_observation_span
                FOR EACH ROW WHEN (NEW.id = %s)
                EXECUTE FUNCTION refuse_synthetic_image_child()
                """,
                [child_id],
            )
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "DROP TRIGGER IF EXISTS refuse_synthetic_image_child "
                "ON tracer_observation_span"
            )
            cursor.execute("DROP FUNCTION refuse_synthetic_image_child()")


REST_SPAN_URL = "/tracer/observation-span/create_otel_span/"


@pytest.fixture
def post_rest_spans(user, workspace):
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

    def post(spans, destination=workspace):
        return client.post(
            REST_SPAN_URL,
            spans,
            format="json",
            HTTP_X_WORKSPACE_ID=str(destination.id),
        )

    return post


@pytest.mark.django_db(transaction=True)
def test_rest_span_replay_reuses_image_event_after_project_rollback(
    auth_client, organization, trace_uploads
):
    root, child = _rest_image_batch()
    trace_id = root["trace_id"]
    root_id, child_id = root["span_id"], child["span_id"]
    url = REST_SPAN_URL
    projects = Project.no_workspace_objects.filter(
        organization=organization, name=root["project_name"]
    )
    spans = ObservationSpan.objects.filter(trace_id=trace_id)
    traces = Trace.no_workspace_objects.filter(pk=trace_id)
    assert not projects.exists()

    with _refuse_child_insert(child_id):
        for attempt in (1, 2):
            response = auth_client.post(url, [root, child], format="json")
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert not projects.exists()
            assert not traces.exists()
            assert not spans.exists()
            assert len(trace_uploads()) == attempt

    # This endpoint returns Created on success, not OK.
    response = auth_client.post(url, [root, child], format="json")
    assert response.status_code == status.HTTP_201_CREATED
    assert projects.count() == 1
    assert traces.count() == 1
    assert set(spans.values_list("pk", flat=True)) == {root_id, child_id}
    ids = trace_uploads()
    assert len(ids) == 3
    assert ids[0] is not None
    assert ids == [ids[0]] * 3


@pytest.mark.django_db(transaction=True)
def test_rest_new_destination_does_not_reuse_rolled_back_workspace_event(
    user, workspace, post_rest_spans, trace_uploads
):
    other_workspace = Workspace.objects.create(
        name="Synthetic second workspace",
        organization=user.organization,
        is_active=True,
        created_by=user,
    )
    root, child = _rest_image_batch()
    projects = Project.no_workspace_objects.filter(
        organization=user.organization, name=root["project_name"]
    )
    trace = Trace.no_workspace_objects.filter(pk=root["trace_id"])
    spans = ObservationSpan.objects.filter(trace_id=root["trace_id"])

    with _refuse_child_insert(child["span_id"]):
        for attempt in (1, 2):
            response = post_rest_spans([root, child], workspace)
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert not (projects.exists() or trace.exists() or spans.exists())
            assert len(trace_uploads()) == attempt

    response = post_rest_spans([root, child], other_workspace)
    assert response.status_code == status.HTTP_201_CREATED
    project = projects.get()
    assert project.workspace_id == other_workspace.id
    assert trace.get().project_id == project.id
    assert set(spans.filter(project=project).values_list("pk", flat=True)) == {
        root["span_id"],
        child["span_id"],
    }
    first, retry, independent = trace_uploads()
    assert UUID(first).version == UUID(independent).version == 5
    assert retry == first
    assert independent != first


@pytest.mark.django_db(transaction=True)
def test_rest_distinct_hex_text_span_ids_keep_independent_image_events(
    post_rest_spans, trace_uploads
):
    root, child = _rest_image_batch()
    lower = "abcdef01" + UUID(root["trace_id"]).hex[:8]
    upper = lower.upper()
    response = post_rest_spans([root, {**child, "span_id": lower}])
    assert response.status_code == status.HTTP_201_CREATED
    response = post_rest_spans([{**child, "span_id": upper}])
    assert response.status_code == status.HTTP_201_CREATED
    spans = ObservationSpan.objects.filter(trace_id=root["trace_id"])
    assert set(spans.values_list("pk", flat=True)) == {root["span_id"], lower, upper}
    first, second = trace_uploads()
    assert UUID(first).version == UUID(second).version == 5
    assert first != second


@pytest.mark.django_db
def test_worker_replay_reuses_image_event_for_protobuf_and_legacy_json(
    organization, user, workspace, trace_uploads
):
    trace_id = uuid4()
    span_bytes = bytes.fromhex("abcdef01") + trace_id.bytes[:4]
    start_time = int(timezone.now().timestamp() * 1_000_000_000)
    request = ExportTraceServiceRequest()
    resource_spans = request.resource_spans.add()
    for key, value in (
        ("project_name", f"synthetic-worker-image-{trace_id.hex}"),
        ("project_type", "observe"),
    ):
        resource_spans.resource.attributes.add(key=key).value.string_value = value
    span = resource_spans.scope_spans.add().spans.add(
        trace_id=trace_id.bytes,
        span_id=span_bytes,
        name="synthetic worker image",
        start_time_unix_nano=start_time,
        end_time_unix_nano=start_time + 100_000_000,
    )
    image = _span_with_images()["attributes"][IMAGE_KEYS[0]]
    span.attributes.add(key=IMAGE_KEYS[0]).value.string_value = image

    # Historical JSON activity payloads used hex IDs, unlike the base64
    # IDs produced when the worker deserializes protobuf bytes to a dict.
    legacy = MessageToDict(request, preserving_proto_field_name=True)
    legacy_span = legacy["resource_spans"][0]["scope_spans"][0]["spans"][0]
    legacy_span["span_id"] = span_bytes.hex().upper()

    for attempt, (payload_format, body) in enumerate(
        (("protobuf", request.SerializeToString()), ("json", json.dumps(legacy))),
        start=1,
    ):
        bulk_create_observation_span_task._original_func(
            payload_storage.store(body),
            organization.id,
            user.id,
            workspace.id,
            payload_format=payload_format,
        )
        assert len(trace_uploads()) == attempt

    first, retry = trace_uploads()
    assert first is not None
    assert retry == first
