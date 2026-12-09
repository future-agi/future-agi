"""Media offload consumers: one resolution budget per response, the remaining
consumers (eval playground, shared links, AI tools), the settable opt-out and
the storage backend guard."""

import base64
import csv
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.utils import media_offload
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    ResolveBudget,
    make_media_ref,
    offload_media,
    project_offload_enabled,
    resolve_media,
)

pytestmark = pytest.mark.django_db

BIG = b"\x89PNG" + b"m" * (DEFAULT_MIN_BYTES + 100)
DATA_URI = f"data:image/png;base64,{base64.b64encode(BIG).decode()}"
OMITTED = "[media omitted"


def _project(organization, workspace, metadata=None):
    return Project.objects.create(
        name=f"Budget {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={} if metadata is None else metadata,
    )


@pytest.fixture(autouse=True)
def object_storage(settings):
    settings.STORAGE_BACKEND = "minio"


@pytest.fixture
def storage(monkeypatch):
    objects = {}

    def read(key, max_bytes):
        if key not in objects:
            raise RuntimeError("no such object")
        return objects[key]

    monkeypatch.setattr(media_offload, "read_media_object", read, raising=False)
    return objects


@pytest.fixture
def media_project(organization, workspace):
    return _project(organization, workspace)


@pytest.fixture
def token(media_project, storage):
    media = ObserveMedia.no_workspace_objects.create(
        organization_id=media_project.organization_id,
        workspace_id=media_project.workspace_id,
        project=media_project,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        mime_type="image/png",
        size_bytes=len(BIG),
        storage_key=f"observe-media/{media_project.organization_id}/{media_project.id}/{uuid.uuid4().hex}.png",
    )
    storage[media.storage_key] = BIG
    return make_media_ref(media)


def _inlined(values) -> int:
    return sum(DATA_URI in json.dumps(value) for value in values)


def _small_response_budget(monkeypatch, items=3):
    monkeypatch.setattr(
        media_offload, "MAX_RESPONSE_RESOLVED_BYTES", items * len(BIG), raising=False
    )


# ---- one budget per response -----------------------------------------------


def test_one_budget_is_shared_by_every_record_of_a_response(media_project, token):
    budget = ResolveBudget(2 * len(BIG))
    records = [
        resolve_media({"output": token}, media_project, budget=budget) for _ in range(5)
    ]
    assert _inlined(records) == 2
    assert all(
        record["output"] == DATA_URI or OMITTED in record["output"]
        for record in records
    )


def test_a_hundred_record_page_stays_under_the_response_budget(
    media_project, token, monkeypatch
):
    from tracer.services.public_query.service import _resolve_media_fields

    _small_response_budget(monkeypatch)
    page = [
        {"id": str(i), "outputs": token, "inputs": token, "attributes": {}}
        for i in range(100)
    ]
    resolved = _resolve_media_fields(page, media_project)
    inlined = sum(
        (record["outputs"] == DATA_URI) + (record["inputs"] == DATA_URI)
        for record in resolved
    )
    assert inlined == 3
    assert OMITTED in resolved[-1]["outputs"]


def test_a_single_record_keeps_its_own_larger_budget(media_project, token):
    from tracer.services.public_query.service import _resolve_media_fields

    record = {"id": "1", "outputs": [token, token, token], "inputs": None}
    assert _resolve_media_fields(record, media_project)["outputs"] == [DATA_URI] * 3


def test_bounded_csv_page_stays_under_the_response_budget(
    media_project, token, monkeypatch
):
    from tracer.utils.bounded_csv import bounded_page_csv_response

    _small_response_budget(monkeypatch)
    response = bounded_page_csv_response(
        rows=[{"span_id": str(i), "output": token} for i in range(20)],
        filename="spans.csv",
        project=media_project,
    )
    cells = list(csv.DictReader(io.StringIO(response.content.decode())))
    assert sum(cell["output"] == DATA_URI for cell in cells) == 3
    assert OMITTED in cells[-1]["output"]


def test_bulk_export_page_stays_under_the_response_budget(
    user, media_project, token, tmp_path, monkeypatch
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_destination import FilesystemExportDestination

    _small_response_budget(monkeypatch)
    job = BulkExportJob.objects.create(
        project=media_project, created_by=user, row_type="spans", format="csv"
    )
    rows = [{"span_id": str(i), "input": token} for i in range(10)]
    run_export(
        str(job.id),
        destination=FilesystemExportDestination(tmp_path),
        read_page=lambda *_: ExportPage(rows=rows, fields=["span_id", "input"]),
    )
    job.refresh_from_db()
    assert job.status == "completed", job.error_message
    import gzip

    raw = (tmp_path / job.file_location).read_bytes()
    text = gzip.decompress(raw).decode() if raw[:2] == b"\x1f\x8b" else raw.decode()
    cells = list(csv.DictReader(io.StringIO(text)))
    assert sum(cell["input"] == DATA_URI for cell in cells) == 3


# ---- eval playground ---------------------------------------------------------


def test_playground_span_context_carries_data_uris_not_tokens(media_project, token):
    from model_hub.utils.eval_playground_span_context import (
        build_span_context,
        resolve_span_context_media,
    )

    span = SimpleNamespace(
        id="s1",
        trace_id=None,
        name="llm",
        observation_type="llm",
        input={"messages": f"![x]({token})"},
        output=token,
        span_attributes={},
        resource_attributes={},
        status="OK",
        status_message=None,
        model=None,
        provider=None,
        start_time=None,
        end_time=None,
        latency_ms=1,
        cost=None,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        metadata={},
        tags=[],
    )
    context = resolve_span_context_media(build_span_context(span), media_project.id)
    assert context["output"] == DATA_URI
    assert context["input"] == {"messages": f"![x]({DATA_URI})"}
    assert "@@@fi-media:" not in json.dumps(context)


def test_playground_media_is_scoped_to_the_spans_project(
    organization, workspace, token
):
    from model_hub.utils.eval_playground_span_context import resolve_span_context_media

    other = _project(organization, workspace)
    out = resolve_span_context_media({"output": token}, other.id)
    assert out["output"] == "[media unavailable]"


# ---- shared links ------------------------------------------------------------


def test_shared_trace_resolves_media_when_privacy_is_off(media_project, token):
    from tracer.utils.shared_trace_projection import project_shared_trace_detail

    detail = {"trace": {"id": "t1", "input": f"![x]({token})"}}
    out = project_shared_trace_detail(detail, media_project.id)
    assert DATA_URI in json.dumps(out)
    assert "@@@fi-media:" not in json.dumps(out)


@pytest.mark.parametrize("mode", ["hide_io", "mask_pii"])
def test_shared_trace_never_resolves_media_under_privacy(
    organization, workspace, token, mode
):
    from tracer.utils.shared_trace_projection import project_shared_trace_detail

    project = _project(
        organization,
        workspace,
        {"pii_redaction_enabled": True, "pii_redaction_mode": mode},
    )
    out = project_shared_trace_detail(
        {"trace": {"id": "t1", "input": f"![x]({token})"}}, project.id
    )
    assert DATA_URI not in json.dumps(out)


# ---- AI tools ----------------------------------------------------------------


def test_read_trace_span_shows_media_not_tokens(media_project, token):
    from ai_tools.tools.tracing.read_trace_span import (
        ReadTraceSpanInput,
        ReadTraceSpanTool,
    )

    span = SimpleNamespace(
        id="span-1",
        name="llm",
        observation_type="llm",
        status="OK",
        model="m",
        latency_ms=1,
        total_tokens=1,
        parent_span_id=None,
        start_time=None,
        input=f"look: {token}",
        output="done",
        metadata={},
        span_events=[],
    )
    reader = MagicMock()
    reader.__enter__.return_value.list_by_trace.return_value = [span]
    trace = SimpleNamespace(project_id=media_project.id)
    context = SimpleNamespace(organization=media_project.organization)
    params = ReadTraceSpanInput(trace_id=uuid.uuid4(), span_id="span-1", exact=True)
    with (
        patch("tracer.models.trace.Trace.objects.get", return_value=trace),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
    ):
        result = ReadTraceSpanTool().execute(params, context)
    assert "@@@fi-media:" not in result.content
    assert DATA_URI in result.content


def _media_token(project, storage, data):
    media = ObserveMedia.no_workspace_objects.create(
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        project=project,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        mime_type="image/png",
        size_bytes=len(data),
        storage_key=f"observe-media/{project.organization_id}/{project.id}/{uuid.uuid4().hex}.png",
    )
    storage[media.storage_key] = data
    return make_media_ref(media)


def _read_span(project, span_input, *, background):
    """read_trace_span (exact=False, so the 3000-char limit) on one span."""
    from ai_tools.tools.tracing.read_trace_span import (
        ReadTraceSpanInput,
        ReadTraceSpanTool,
    )

    span = SimpleNamespace(
        id="span-1",
        name="llm",
        observation_type="llm",
        status="OK",
        model="m",
        latency_ms=1,
        total_tokens=1,
        parent_span_id=None,
        start_time=None,
        input=span_input,
        output="done",
        metadata={},
        span_events=[],
    )
    reader = MagicMock()
    reader.__enter__.return_value.list_by_trace.return_value = [span]
    trace = SimpleNamespace(project_id=project.id)
    guard = (
        SimpleNamespace(check=lambda: None, completion_witness=None)
        if background
        else None
    )
    context = SimpleNamespace(
        organization=project.organization, background_analysis=guard
    )
    params = ReadTraceSpanInput(trace_id=uuid.uuid4(), span_id="span-1", exact=False)
    with (
        patch("tracer.models.trace.Trace.objects.get", return_value=trace),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
        # The background parameter binding is covered by the payload suites.
        patch(
            "ee.agenthub.traceerroragent.background_payload_tools."
            "require_tool_parameters"
        ),
    ):
        return ReadTraceSpanTool().execute(params, context).content


def _printed_input(content):
    return content.split("### Input\n\n```\n", 1)[1].split("\n```", 1)[0]


# Fits resolve_media's 3/4 budget (2250 bytes) and its data URI alone fits the
# 3000-char limit, but with the field's other text the field is too long.
NEAR_MAX = b"\x89PNG" + b"n" * 2196
NEAR_MAX_URI = f"data:image/png;base64,{base64.b64encode(NEAR_MAX).decode()}"
PREFIX = "x" * 100 + " "


def test_background_read_never_cuts_a_field_made_long_by_its_media(
    media_project, storage
):
    from ai_tools.tools.tracing.read_trace_span import LARGE_SPAN_THRESHOLD

    token = _media_token(media_project, storage, NEAR_MAX)
    assert len(PREFIX + NEAR_MAX_URI) > LARGE_SPAN_THRESHOLD
    content = _read_span(media_project, PREFIX + token, background=True)
    printed = _printed_input(content)
    assert "chars omitted" not in content
    assert NEAR_MAX_URI not in content
    assert "@@@fi-media:" not in content
    assert printed == PREFIX + f"[media omitted: image/png, {len(NEAR_MAX)} bytes]"
    assert len(printed) <= LARGE_SPAN_THRESHOLD


def test_background_read_inlines_small_media(media_project, storage):
    small = b"\x89PNG" + b"s" * 596
    token = _media_token(media_project, storage, small)
    content = _read_span(media_project, f"look: {token}", background=True)
    uri = f"data:image/png;base64,{base64.b64encode(small).decode()}"
    assert _printed_input(content) == f"look: {uri}"
    assert OMITTED not in content


def test_foreground_read_still_cuts_a_long_field(media_project, storage):
    token = _media_token(media_project, storage, NEAR_MAX)
    content = _read_span(media_project, PREFIX + token, background=False)
    assert "chars omitted" in content
    assert OMITTED not in content


# ---- the opt-out is settable -------------------------------------------------


def test_update_project_name_stores_the_opt_out_as_a_boolean(auth_client, project):
    response = auth_client.post(
        "/tracer/project/update_project_name/",
        {
            "project_id": str(project.id),
            "name": project.name,
            "media_offload_enabled": False,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    project.refresh_from_db()
    assert project.metadata["media_offload_enabled"] is False
    assert project_offload_enabled(project) is False
    response = auth_client.post(
        "/tracer/project/update_project_name/",
        {
            "project_id": str(project.id),
            "name": project.name,
            "media_offload_enabled": True,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    project.refresh_from_db()
    assert project.metadata["media_offload_enabled"] is True
    assert project_offload_enabled(project) is True


def test_the_opt_out_must_be_a_boolean():
    from tracer.serializers.project import ProjectNameUpdateSerializer

    serializer = ProjectNameUpdateSerializer(
        data={
            "project_id": "00000000-0000-0000-0000-000000000001",
            "name": "Test project",
            "media_offload_enabled": "perhaps",
        }
    )
    assert not serializer.is_valid()
    assert "media_offload_enabled" in serializer.errors


def test_a_string_false_in_metadata_is_not_an_opt_out(organization, workspace):
    project = _project(organization, workspace, {"media_offload_enabled": "false"})
    assert project_offload_enabled(project) is True


# ---- storage backends other than S3 and MinIO --------------------------------


@pytest.mark.parametrize("backend", ["gcs", "local", "", None])
def test_offload_is_off_without_s3_or_minio(organization, workspace, settings, backend):
    settings.STORAGE_BACKEND = backend
    project = _project(organization, workspace)
    assert project_offload_enabled(project) is False
    with patch("tracer.utils.media_offload.put_media_object") as put:
        value = {"input": DATA_URI}
        assert offload_media(value, project) == value
    put.assert_not_called()


@pytest.mark.parametrize("backend", ["s3", "minio"])
def test_offload_stays_on_with_s3_or_minio(organization, workspace, settings, backend):
    settings.STORAGE_BACKEND = backend
    assert project_offload_enabled(_project(organization, workspace)) is True
