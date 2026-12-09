"""Media offload ON by default: every consumer of span data resolves an
offloaded media token back to a data URI server-side (evaluations, dataset
add-from-trace, exports, the public query API), the default is on with an
explicit opt-out, and a PII-redacting project never offloads."""

import base64
import csv
import io
import json
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.utils import media_offload
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    make_media_ref,
    offload_media,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
BIG = b"\x89PNG" + b"m" * (DEFAULT_MIN_BYTES + 100)
DATA_URI = f"data:image/png;base64,{base64.b64encode(BIG).decode()}"
UNAVAILABLE = "[media unavailable]"


def _project(organization, workspace, name="Media consumers", metadata=None):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={} if metadata is None else metadata,
    )


def _media(project, payload=BIG, mime="image/png"):
    return ObserveMedia.no_workspace_objects.create(
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        project=project,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        mime_type=mime,
        size_bytes=len(payload),
        storage_key=f"observe-media/{project.organization_id}/{project.id}/{uuid.uuid4().hex}.png",
    )


@pytest.fixture
def storage(monkeypatch):
    """Stored objects by key; reads of any other key fail like storage would."""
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
    media = _media(media_project)
    storage[media.storage_key] = BIG
    return make_media_ref(media)


# ---- the shared resolver ---------------------------------------------------


def _resolve(*args, **kwargs):
    resolve = getattr(media_offload, "resolve_media", None)
    assert resolve is not None, "media_offload.resolve_media is missing"
    return resolve(*args, **kwargs)


def test_resolver_replaces_a_token_inside_any_value_with_its_data_uri(
    media_project, token
):
    value = {"messages": [{"content": f"see ![x]({token}) ok"}], "raw": token, "n": 3}
    out = _resolve(value, media_project)
    assert out == {
        "messages": [{"content": f"see ![x]({DATA_URI}) ok"}],
        "raw": DATA_URI,
        "n": 3,
    }
    # A project id works as well as the project.
    assert _resolve(token, str(media_project.id)) == DATA_URI


def test_resolver_never_resolves_another_projects_media(
    organization, workspace, media_project, token
):
    other = _project(organization, workspace, "Other project")
    assert _resolve(f"a {token} b", other) == f"a {UNAVAILABLE} b"


def test_a_missing_or_unreadable_object_becomes_a_placeholder_never_an_error(
    media_project, storage
):
    unread = _media(media_project)  # no stored object: the read fails
    deleted = _media(media_project)
    storage[deleted.storage_key] = BIG
    ObserveMedia.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)
    unknown = f"@@@fi-media:{uuid.uuid4()}:image/png:5000@@@"
    out = _resolve(
        [make_media_ref(unread), make_media_ref(deleted), unknown], media_project
    )
    assert out == [UNAVAILABLE] * 3


def test_media_past_the_size_cap_is_omitted_with_a_placeholder(media_project, token):
    out = _resolve([token, token], media_project, max_bytes=len(BIG) - 1)
    assert out[0] == out[1]
    assert out[0].startswith("[media omitted: image/png")
    assert "data:" not in out[0]


def test_a_pii_redacting_project_resolves_nothing(media_project, token):
    media_project.metadata = {"pii_redaction_enabled": True}
    media_project.save(update_fields=["metadata"])
    assert _resolve(token, media_project) == UNAVAILABLE


def test_values_without_tokens_come_back_untouched(media_project):
    value = {"input": "plain text", "output": ["x", 1]}
    with patch("tracer.models.observe_media.ObserveMedia.no_workspace_objects") as rows:
        assert _resolve(value, media_project) is value
    rows.filter.assert_not_called()


# ---- default on, opt-out, PII ---------------------------------------------


@pytest.mark.parametrize("metadata", [{}, None, {"other": 1}])
def test_offload_is_on_by_default(organization, workspace, metadata):
    project = _project(organization, workspace, "Default")
    project.metadata = metadata
    with patch(PUT) as put:
        out = offload_media({"input": DATA_URI}, project)
    put.assert_called_once()
    assert out["input"].startswith("@@@fi-media:")


def test_a_project_opts_out_with_an_explicit_false(organization, workspace):
    project = _project(
        organization, workspace, "Opted out", {"media_offload_enabled": False}
    )
    with patch(PUT) as put:
        assert offload_media({"input": DATA_URI}, project) == {"input": DATA_URI}
    put.assert_not_called()
    assert ObserveMedia.no_workspace_objects.count() == 0


@pytest.mark.parametrize("mode", [None, "mask_pii", "hide_io"])
@pytest.mark.parametrize("opt_in", [None, True])
def test_a_pii_redacting_project_never_offloads(organization, workspace, mode, opt_in):
    metadata = {"pii_redaction_enabled": True}
    if mode:
        metadata["pii_redaction_mode"] = mode
    if opt_in is not None:
        metadata["media_offload_enabled"] = opt_in
    project = _project(organization, workspace, "PII", metadata)
    with patch(PUT) as put:
        assert offload_media({"input": DATA_URI}, project) == {"input": DATA_URI}
    put.assert_not_called()


def test_module_docstring_no_longer_lists_unconverted_consumers():
    doc = media_offload.__doc__
    assert "OFF unless" not in doc
    assert "TODO before this can be on by default" not in doc
    assert "resolve_media" in doc


# ---- consumer: evaluations ---------------------------------------------------


class EngineReached(BaseException):
    """Stop where the eval engine would receive its inputs."""


@pytest.mark.parametrize("path", ["span", "trace", "session"])
def test_eval_engine_receives_a_data_uri_not_a_token(
    monkeypatch, media_project, token, path
):
    from tracer.utils import eval as eval_utils

    project = media_project
    trace = SimpleNamespace(
        id=uuid.uuid4(), project=project, project_id=project.id, session=None
    )
    span = SimpleNamespace(
        id=uuid.uuid4().hex[:16],
        trace=trace,
        trace_id=trace.id,
        project=project,
        project_id=project.id,
    )
    session = SimpleNamespace(id=uuid.uuid4(), project=project, project_id=project.id)
    template = SimpleNamespace(
        id=uuid.uuid4(),
        template_type="single",
        config={"eval_type_id": "CustomCodeEval"},
    )
    config = SimpleNamespace(
        id=uuid.uuid4(),
        eval_template=template,
        model="turing_large",
        project_id=project.id,
        config={},
        kb_id=None,
    )
    params = {"input": f"look ![x]({token})"}
    usage = []

    def cost_log(**kwargs):
        usage.append(kwargs)
        return SimpleNamespace(status="processing", config={}, log_id=uuid.uuid4())

    def engine(_run, request, **_):
        raise EngineReached(request)

    monkeypatch.setattr(eval_utils, "log_and_deduct_cost_for_api_request", cost_log)
    monkeypatch.setattr(eval_utils.CustomEvalConfig.objects, "get", lambda **_: config)
    monkeypatch.setattr(eval_utils, "_stamp_eval_version", lambda *_: None)
    monkeypatch.setattr(
        eval_utils, "_inject_ground_truth", lambda run_params, *_, **__: run_params
    )
    monkeypatch.setattr(eval_utils, "_collect_run_warnings", lambda *_, **__: [])
    monkeypatch.setattr(eval_utils, "_run_eval_with_cost", engine)
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda _, run_params, **__: (None, run_params),
    )
    metering = pytest.importorskip(
        "ee.usage.services.metering", reason="eval usage capture requires ee/"
    )
    monkeypatch.setattr(
        metering, "check_usage", lambda *_: SimpleNamespace(allowed=True)
    )

    with pytest.raises(EngineReached) as reached:
        if path == "span":
            eval_utils._execute_evaluation(
                span.id,
                config.id,
                None,
                "observe",
                run_params=params,
                observation_span=span,
            )
        elif path == "trace":
            eval_utils._execute_evaluation_for_trace(
                trace=trace,
                anchor_span=span,
                custom_eval_config=config,
                eval_task_id=None,
                run_params=params,
            )
        else:
            eval_utils._execute_evaluation_for_session(
                trace_session=session,
                custom_eval_config=config,
                eval_task_id=None,
                run_params=params,
            )

    request = reached.value.args[0]
    assert request.inputs["input"] == f"look ![x]({DATA_URI})"
    # The cost log keeps the short token, never the bytes.
    assert usage and DATA_URI not in json.dumps(usage[0]["config"], default=str)


# ---- consumer: dataset add-from-trace ---------------------------------------


@pytest.fixture
def dataset_worker(monkeypatch):
    from model_hub.models import develop_dataset
    from model_hub.services import row_sources
    from tracer.services.clickhouse import v2
    from tracer.tasks import dataset as dataset_tasks

    reader = Mock()
    monkeypatch.setattr(v2, "get_reader", lambda: nullcontext(reader))
    monkeypatch.setattr(dataset_tasks, "close_old_connections", Mock())
    monkeypatch.setattr("tfc.temporal.drop_in.decorator.close_old_connections", Mock())
    order_query = Mock()
    order_query.order_by.return_value.values_list.return_value.first.return_value = None
    monkeypatch.setattr(
        develop_dataset.Row.all_objects, "filter", Mock(return_value=order_query)
    )
    rows = Mock(side_effect=lambda values: values)
    cells = Mock()
    monkeypatch.setattr(develop_dataset.Row.objects, "bulk_create", rows)
    monkeypatch.setattr(develop_dataset.Cell.objects, "bulk_create", cells)
    monkeypatch.setattr(row_sources, "record_row_sources", Mock())

    def run(span, project_id, org_id):
        reader.export_fields_by_ids.return_value = {span["id"]: span}
        mapping = [
            {
                "column_id": str(uuid.uuid4()),
                "column_name": "input",
                "span_field": "input",
            }
        ]
        dataset_tasks.process_spans_chunk_task.run_sync(
            [span["id"]],
            str(uuid.uuid4()),
            mapping,
            project_id=project_id,
            org_id=org_id,
        )
        return cells.call_args.args[0][0].value

    return run


def test_dataset_add_from_trace_writes_a_data_uri_not_a_token(
    dataset_worker, media_project, token
):
    span = {"id": "span-media", "input": json.dumps({"q": f"![x]({token})"})}
    value = dataset_worker(
        span, str(media_project.id), str(media_project.organization_id)
    )
    assert "@@@fi-media:" not in value
    assert json.loads(value) == {"q": f"![x]({DATA_URI})"}


def test_dataset_add_from_trace_scopes_media_to_the_spans_project(
    dataset_worker, organization, workspace, token
):
    other = _project(organization, workspace, "Importing project")
    span = {"id": "span-media", "input": token}
    value = dataset_worker(span, str(other.id), str(other.organization_id))
    assert value == UNAVAILABLE


# ---- consumer: exports -------------------------------------------------------


@pytest.mark.parametrize("file_format", ["csv", "parquet"])
def test_bulk_export_writes_a_data_uri_not_a_token(
    user, media_project, token, tmp_path, file_format
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_destination import FilesystemExportDestination

    job = BulkExportJob.objects.create(
        project=media_project, created_by=user, row_type="spans", format=file_format
    )
    rows = [{"span_id": "s1", "input": f"![x]({token})"}]
    run_export(
        str(job.id),
        destination=FilesystemExportDestination(tmp_path),
        read_page=lambda *_: ExportPage(rows=rows, fields=["span_id", "input"]),
    )
    job.refresh_from_db()
    assert job.status == "completed", job.error_message
    path = tmp_path / job.file_location
    if file_format == "csv":
        import gzip

        raw = path.read_bytes()
        text = gzip.decompress(raw).decode() if raw[:2] == b"\x1f\x8b" else raw.decode()
        cells = list(csv.DictReader(io.StringIO(text)))
        assert cells[0]["input"] == f"![x]({DATA_URI})"
    else:
        import pyarrow.parquet as pq

        table = pq.read_table(path).to_pylist()
        assert table[0]["input"] == f"![x]({DATA_URI})"


def test_bounded_csv_export_writes_a_data_uri_not_a_token(media_project, token):
    from tracer.utils.bounded_csv import bounded_page_csv_response

    response = bounded_page_csv_response(
        rows=[{"span_id": "s1", "output": token}],
        filename="spans.csv",
        project=media_project,
    )
    cells = list(csv.DictReader(io.StringIO(response.content.decode())))
    assert cells[0]["output"] == DATA_URI


# ---- consumer: the public query API ----------------------------------------


def _public_rows(token):
    row = {
        "id": "run-1",
        "trace_id": "trace-1",
        "public_start_us": 1,
        "name": "llm",
        "observation_type": "llm",
    }
    content = {
        "id": "run-1",
        "trace_id": "trace-1",
        "public_start_us": 1,
        "input": json.dumps({"messages": f"![x]({token})"}),
        "output": token,
        "attrs_string": {"input.value": token},
        "attrs_number": {},
        "attrs_bool": {},
    }
    return row, content


@pytest.mark.parametrize("resource", ["runs", "traces"])
def test_public_query_get_returns_a_data_uri_not_a_token(
    monkeypatch, media_project, token, resource
):
    from tracer.services.public_query import service

    row, content = _public_rows(token)
    results = iter([[row], [content], []])
    monkeypatch.setattr(service, "_execute", lambda *_a, **_k: next(results))
    record = service.get_resource(
        media_project,
        resource,
        "run-1",
        select="id,inputs,outputs" + (",attributes" if resource == "runs" else ""),
    )
    assert record["inputs"] == {"messages": f"![x]({DATA_URI})"}
    assert record["outputs"] == DATA_URI
    if resource == "runs":
        assert record["attributes"]["input.value"] == DATA_URI


def test_public_query_never_resolves_another_projects_media(
    monkeypatch, organization, workspace, token
):
    from tracer.services.public_query import service

    other = _project(organization, workspace, "Queried project")
    row, content = _public_rows(token)
    results = iter([[row], [content]])
    monkeypatch.setattr(service, "_execute", lambda *_a, **_k: next(results))
    record = service.get_resource(other, "runs", "run-1", select="id,outputs")
    assert record["outputs"] == UNAVAILABLE


# ---- review follow-ups ----------------------------------------------------------


def test_a_span_with_several_large_items_keeps_them_all(media_project, storage):
    # Each item fits the ingest cap; together they pass one item's cap.
    payload = b"\x89PNG" + b"L" * (6 * 1024 * 1024)
    first, second = _media(media_project, payload), _media(media_project, payload)
    storage[first.storage_key] = payload
    storage[second.storage_key] = payload
    out = _resolve([make_media_ref(first), make_media_ref(second)], media_project)
    assert all(item.startswith("data:image/png;base64,") for item in out)


def test_dataset_import_from_traces_writes_a_data_uri_not_a_token(
    monkeypatch, media_project, token
):
    from model_hub.services import dataset_imports
    from tracer.services.clickhouse import v2
    from tracer.views import dataset as dataset_views

    reader = Mock()
    reader.export_fields_by_ids.return_value = {
        "root-1": {"id": "root-1", "input": token, "output": "ok"}
    }
    monkeypatch.setattr(v2, "get_reader", lambda: nullcontext(reader))
    monkeypatch.setattr(
        dataset_views, "_root_span_ids_for_trace_ids", lambda *_: ["root-1"]
    )
    rows = dataset_imports.trace_rows(None, media_project, {"trace_ids": ["t-1"]})
    assert rows == [{"input": DATA_URI, "output": "ok"}]


@pytest.fixture(autouse=True)
def object_storage_backend(settings):
    """Offload needs S3 or MinIO storage."""
    settings.STORAGE_BACKEND = "minio"
