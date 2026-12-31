"""Skill file-read evidence stays out of every read path at its real limits.

Each read path is driven at the bound it ships with and one past it: the trace
detail span cap, the dataset export read and child-tree batches, the read
tool's section limit, the value-read limits, the attribute key byte limit, the
property value page limit, the sampling key length, and the list page and key
bounds. The ClickHouse paths read a private database with the full v2 schema
whose rows hold the historical evidence a read can still find (written past the
ingest scrub): a synthetic reported text in every column a path returns, beside
the bounded ordinals and counts the namespace may serve.
"""

import json
import os
import re
import threading
import uuid
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from ai_tools.tools.tracing.read_trace_span import DEFAULT_AUX_MAX_CHARS
from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
    _open_ch_test_native_client,
)
from tracer.serializers.trace import (
    TraceExportQuerySerializer,
    TraceObserveListQuerySerializer,
    TraceVoiceCallListQuerySerializer,
    UsersQuerySerializer,
)
from tracer.services import users_list_manager
from tracer.services.clickhouse.attribute_reads import (
    ATTRIBUTE_READ_MAX_PROJECTS,
    ATTRIBUTE_READ_MAX_VALUES,
    ATTRIBUTE_VALUE_CURSOR_MAX_PAGE_SIZE,
    AttributeReadSelector,
    IncompleteLatestStateReplay,
)
from tracer.services.clickhouse.exact_attribute_detail import (
    EXACT_ATTRIBUTE_DETAIL_HORIZON_DAYS,
    read_exact_attribute_detail,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS, adapt, row_to_tuple
from tracer.services.clickhouse.v2.property_catalog.value_reader import (
    PROPERTY_CATALOG_VALUE_MAX_PAGE_SIZE,
    PropertyCatalogValueReader,
)
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    retrieve_trace_detail_ch,
)
from tracer.services.clickhouse.v2.span_reader import (
    CHSpanReader,
    chspan_to_annotation_source_dict,
)
from tracer.tasks.dataset import (
    CH_CHILD_TREE_TRACE_BATCH_SIZE,
    CH_EXPORT_READ_BATCH_SIZE,
)
from tracer.tests.test_ch25_trace_detail_v2 import _patch_v2_pg
from tracer.tests.test_current_property_catalog import SCOPE, Executor, value_row
from tracer.tests.test_filter_attribute_key_binding import leaf
from tracer.tests.test_session_list_bounded_view import (
    _attribute_filter,
    _bounded_page,
    _builder_class_mock,
    _view_and_request,
)
from tracer.tests.test_skill_files_read_sanitizer import (
    KEPT_ATTRIBUTES,
    KEPT_EVENTS,
    KEPT_NONSPAN,
    LOAD,
    NESTED_NAME,
    OTHER_NESTED,
    PATHS,
    QUOTED,
)
from tracer.tests.test_user_attribute_native_key_collision import (
    PROJECT as USERS_PROJECT,
)
from tracer.utils.attribute_suggestion_contract import ATTRIBUTE_KEY_MAX_UTF8_BYTES
from tracer.utils.skill_files_read import (
    DROPPED_COUNT_KEY,
    MAX_COUNT,
    MAX_ENTRIES,
    MAX_ORDINAL,
    ORDINAL_KEY,
    PREFIX,
    UNMANAGED_COUNT_KEY,
)


class _NativeAnalytics:
    """The analytics executor shape trace detail reads use, on a native client."""

    def __init__(self, client):
        self._client = client

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        rows, columns = self._client.execute(
            query,
            params,
            settings={**settings, "max_execution_time": max(timeout_ms / 1000, 5.0)},
            with_column_types=True,
        )
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows], complete=True
        )


def _ci_requires_clickhouse() -> bool:
    """CI must run the ClickHouse proof tests instead of skipping them."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _reader(http) -> CHSpanReader:
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = http
    return reader


# A synthetic reported text: what an emitter wrote under the namespace, which
# no read path may serve. Not a URL, so no recording check reads it.
MARKER = "reported-text-" + uuid.uuid4().hex
PROJECT_ID = str(uuid.uuid4())
ORG_ID = str(uuid.uuid4())
# Recent, so the spans table's 90-day TTL never drops seeded rows mid-test, and
# on the half hour, so a batch cannot straddle the toDate partition edge.
BASE_TIME = (datetime.now(UTC) - timedelta(hours=1)).replace(
    minute=30, second=0, microsecond=0
)

SPAN_CAP = trace_detail_reads._MAX_PHYSICAL_SPANS
TRACE_SPAN_COUNTS = {"capped": SPAN_CAP, "over": SPAN_CAP + 1}
# Each trace's span ids start with its own four-character tag.
TAGS = {"capped": "cap0", "over": "ovr0", "concurrent": "cnc0", "nested": "nst0"}
_READ_TRACE_DETAIL = trace_detail_reads.read_trace_detail

NONSPAN_EVIDENCE = {"fi.skill.files_read.text": MARKER, "kept": "value"}
SKILL_TEXT = json.dumps({"files_read": {"text": MARKER}, **LOAD})
STRING_ATTRIBUTES = {
    "fi.skill.files_read.text": MARKER,
    "fi.skill": SKILL_TEXT,
    "kept": "value",
}
KEPT_STRING_ATTRIBUTES = {"fi.skill": LOAD, "kept": "value"}
EVIDENCE_VALUE_KEYS = ("fi.skill.files_read.text", "fi.skill", "fi")

# A span stored with a file-read key nested, under its own full name, below
# other keys (flattened, "fi.skill.fi.skill.files_read.path" is outside the
# namespace prefix), beside ordinary nested keys in other namespaces. The typed
# string map can hold it only as container text; the JSON columns hold it as
# nested objects and list items.
NESTED_NONSPAN = {
    "fi.skill": {NESTED_NAME: PATHS[0]},
    "app": {NESTED_NAME: PATHS[0], **OTHER_NESTED},
    "kept": "value",
}
KEPT_NESTED_NONSPAN = {"app": OTHER_NESTED, "kept": "value"}
# The same map as the ClickHouse JSON columns (metadata, resource_attrs) return
# it: each dotted key is a path, so it reads back as nested maps.
KEPT_NESTED_STORED = {
    "app": {
        "fi": {"skill": {"files_reader": "kept"}},
        "other": {"files_read": {"path": "kept"}},
    },
    "kept": "value",
}
KEPT_NESTED_EVENTS = [{"name": "read", "attributes": KEPT_NESTED_NONSPAN}]
NESTED_STRING_ATTRIBUTES = {
    "fi.skill": json.dumps({NESTED_NAME: PATHS[0], **LOAD}),
    "kept": "value",
}
NESTED_EXTRA = {
    ORDINAL_KEY: [1],
    "fi": {"skill": {NESTED_NAME: PATHS[0]}, "x": 1},
    "app": {NESTED_NAME: PATHS[0], **OTHER_NESTED},
    "items": [{"fi.skill.files_read": [PATHS[0]], **OTHER_NESTED}],
    "eval_attributes": {"fi.skill": {NESTED_NAME: PATHS[0]}, **KEPT_ATTRIBUTES},
}
KEPT_NESTED_EXTRA = {
    ORDINAL_KEY: [1],
    "fi": {"x": 1},
    "app": OTHER_NESTED,
    "items": [OTHER_NESTED],
}


def _span_id(tag, index):
    return f"{tag}{index:012x}"


def _span_index(span_id):
    return int(str(span_id)[4:], 16)


def _ordinals(index):
    """The ordinals stored on span ``index``: the full bounded list on even
    spans, one entry past it on odd ones (dropped on read, counts kept)."""
    if index % 2:
        return list(range(MAX_ENTRIES + 1))
    return [index * MAX_ENTRIES + k for k in range(MAX_ENTRIES - 1)] + [
        MAX_ORDINAL - index
    ]


def _bounded_evidence(index):
    """The only evidence a read may serve for span ``index``."""
    kept = {UNMANAGED_COUNT_KEY: index, DROPPED_COUNT_KEY: MAX_COUNT - index}
    if not index % 2:
        kept[ORDINAL_KEY] = _ordinals(index)
    return kept


def _span_kept(index):
    """Span attributes as a read serves them without ``eval_attributes``."""
    return {**KEPT_STRING_ATTRIBUTES, **_bounded_evidence(index)}


def _merged_kept(index):
    """Span attributes as the merged readers serve them."""
    return {**_span_kept(index), "eval_attributes": KEPT_ATTRIBUTES}


def _extra_kept(index):
    """The overflow column as the dataset export serves it."""
    kept = {"eval_attributes": KEPT_ATTRIBUTES}
    if not index % 2:
        kept[ORDINAL_KEY] = _ordinals(index)
    return kept


def _nested_span_kept(index):
    """A nested-shape span's attributes as a read serves them without
    ``eval_attributes``: the ordinary nested keys, and the bounded counts."""
    return {
        "fi.skill": LOAD,
        "kept": "value",
        **KEPT_NESTED_EXTRA,
        UNMANAGED_COUNT_KEY: index,
        DROPPED_COUNT_KEY: MAX_COUNT - index,
    }


def _nested_merged_kept(index):
    return {**_nested_span_kept(index), "eval_attributes": KEPT_ATTRIBUTES}


def _assert_no_evidence(served):
    text = served if isinstance(served, str) else json.dumps(served, default=str)
    assert MARKER not in text
    assert PATHS[0] not in text


def _evidence_row(
    project_id,
    org_id,
    trace_id,
    tag,
    index,
    *,
    parent="",
    observation_type="llm",
    metadata=None,
    nested=False,
):
    """One ``spans`` row holding historical evidence in every column a read
    path returns. ``adapt`` scrubs evidence on the way in, so the columns are
    written again after it, as rows stored before the scrub still hold them.
    With ``nested``, the evidence is the file-read key nested under its own
    name below other keys, beside ordinary nested keys."""
    nonspan = NESTED_NONSPAN if nested else NONSPAN_EVIDENCE
    extra = (
        NESTED_EXTRA
        if nested
        else {
            ORDINAL_KEY: _ordinals(index),
            "fi.skill.files_read.name": MARKER,
            "eval_attributes": QUOTED,
        }
    )
    start = BASE_TIME + timedelta(milliseconds=index)
    row = adapt(
        {
            "id": _span_id(tag, index),
            "project_id": project_id,
            "org_id": org_id,
            "trace_id": trace_id,
            "parent_span_id": parent,
            "name": f"span-{index}",
            "observation_type": observation_type,
            "start_time": start,
            "end_time": start + timedelta(milliseconds=1),
            "status": "OK",
            "created_at": start,
        }
    )
    return row_to_tuple(
        replace(
            row,
            attrs_string=dict(
                NESTED_STRING_ATTRIBUTES if nested else STRING_ATTRIBUTES
            ),
            attrs_number={
                UNMANAGED_COUNT_KEY: float(index),
                DROPPED_COUNT_KEY: float(MAX_COUNT - index),
            },
            attrs_bool={},
            attributes_extra=json.dumps(extra),
            resource_attrs=json.dumps(nonspan),
            metadata=json.dumps({**nonspan, **(metadata or {})}),
            span_events=json.dumps([{"name": "read", "attributes": nonspan}]),
        )
    )


def _trace_rows(trace_id, tag, indexes, *, nested=False):
    """A conversation root (index 0) and its children, in the seeded project."""
    root = _span_id(tag, 0)
    return [
        _evidence_row(
            PROJECT_ID,
            ORG_ID,
            trace_id,
            tag,
            index,
            parent="" if index == 0 else root,
            observation_type="conversation" if index == 0 else "llm",
            nested=nested,
        )
        for index in indexes
    ]


def _insert(http, rows):
    http.insert("spans", rows, column_names=list(CH_INSERT_COLUMNS))


def _batch_sizes(count, size):
    return [size] * (count // size) + ([count % size] if count % size else [])


def _detail_spans(result):
    pending = list(result["observation_spans"])
    while pending:
        entry = pending.pop()
        pending.extend(entry["children"])
        yield entry["observation_span"]


def _patch_detail_read(stack):
    """Postgres patched as the trace-detail unit tests patch it, scoped to the
    seeded project, while the ClickHouse read runs for real. The score table
    is not part of the v2 schema, so the read leaves annotations out, as the
    span detail read does."""
    from tracer.models.project import Project

    _patch_v2_pg(stack, project_accessible=True)
    projects = MagicMock()
    scope = projects.filter.return_value.values_list.return_value
    scope.__getitem__.return_value = [PROJECT_ID]
    stack.enter_context(patch.object(Project, "no_workspace_objects", projects))

    def read_without_annotations(**kwargs):
        return _READ_TRACE_DETAIL(**kwargs, include_annotations=False)

    stack.enter_context(
        patch.object(trace_detail_reads, "read_trace_detail", read_without_annotations)
    )


@pytest.fixture(scope="module")
def evidence_store():
    """One trace at the trace-detail span cap and one a span past it, every
    span carrying historical evidence, in a private v2 database."""
    with ExitStack() as stack:
        try:
            database = stack.enter_context(
                _ch_test_owned_database("test_skill_evidence_")
            )
            _ch_test_apply_v2_schema(database)
            http = _open_ch_test_http_client(database=database)
            stack.callback(http.close)
            native = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            if _ci_requires_clickhouse():
                pytest.fail(
                    "the skill evidence scale tests must run in CI, but the test"
                    f" ClickHouse was not available: {exc}",
                    pytrace=False,
                )
            raise
        traces = {}
        for name, count in TRACE_SPAN_COUNTS.items():
            trace_id = str(uuid.uuid4())
            _insert(http, _trace_rows(trace_id, TAGS[name], range(count)))
            traces[name] = trace_id
        yield SimpleNamespace(
            database=database, http=http, native=native, traces=traces
        )


def _assert_first_spans_without_evidence(result):
    """The first spans up to the cap, each with what a read may serve of it."""
    spans = list(_detail_spans(result))
    assert sorted(_span_index(span["id"]) for span in spans) == list(range(SPAN_CAP))
    for span in spans:
        index = _span_index(span["id"])
        assert span["metadata"] == KEPT_NONSPAN, index
        assert span["span_events"] == KEPT_EVENTS, index
        assert span["span_attributes"] == _merged_kept(index), index
    assert result["trace"]["metadata"] == KEPT_NONSPAN
    _assert_no_evidence(result)


@pytest.mark.integration
def test_trace_detail_at_the_span_cap_serves_no_evidence(evidence_store):
    analytics = _NativeAnalytics(evidence_store.native)
    with ExitStack() as stack:
        _patch_detail_read(stack)
        result = retrieve_trace_detail_ch(
            MagicMock(), MagicMock(), evidence_store.traces["capped"], analytics
        )

    _assert_first_spans_without_evidence(result)
    assert not {"spans_truncated", "trace_span_count"} & set(result)


@pytest.mark.integration
def test_trace_detail_one_span_past_the_cap_serves_the_first_ones(evidence_store):
    analytics = _NativeAnalytics(evidence_store.native)
    statements = []

    def execute_read(statement, params, *, timeout_ms, settings):
        # The caps in ``settings`` are in the statement's own clause too.
        statements.append(statement)
        rows, columns = evidence_store.native.execute(
            statement, params, with_column_types=True
        )
        return rows, columns, 0.0

    with ExitStack() as stack:
        _patch_detail_read(stack)
        # A span is left out, so the recording gate reads every stored row of
        # the trace, here from the seeded database.
        stack.enter_context(
            patch(
                "simulate.utils.recording_visibility.organization_has_calls",
                return_value=True,
            )
        )
        stack.enter_context(
            patch(
                "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
                return_value=SimpleNamespace(execute_read=execute_read),
            )
        )
        result = retrieve_trace_detail_ch(
            MagicMock(), MagicMock(), evidence_store.traces["over"], analytics
        )

    assert statements
    _assert_first_spans_without_evidence(result)
    assert result["spans_truncated"] is True
    assert result["trace_span_count"] == SPAN_CAP + 1


@pytest.mark.integration
@pytest.mark.parametrize(
    "trace,status_code,expected_code",
    # The span view takes no partial trace: past the cap its read raises
    # span_limit_exceeded; the view logs that code and answers
    # service_unavailable.
    [("capped", 200, None), ("over", 503, "service_unavailable")],
    ids=["at-span-cap", "one-past-span-cap"],
)
def test_span_detail_at_and_past_the_span_cap(
    evidence_store, trace, status_code, expected_code
):
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.project import Project
    from tracer.views.observation_span import ObservationSpanView

    index = TRACE_SPAN_COUNTS[trace] - 1
    projects = MagicMock()
    scope = projects.filter.return_value.values_list.return_value
    scope.__getitem__.return_value = [PROJECT_ID]
    configs = MagicMock()
    no_configs = configs.filter.return_value.select_related.return_value
    no_configs.__getitem__.return_value = []
    organization = SimpleNamespace(id=ORG_ID)
    request = SimpleNamespace(
        organization=organization,
        workspace=None,
        user=SimpleNamespace(organization=organization),
    )

    with (
        patch.object(Project, "no_workspace_objects", projects),
        patch.object(CustomEvalConfig, "no_workspace_objects", configs),
        patch(
            "tracer.views.observation_span.V2AnalyticsQueryService",
            return_value=_NativeAnalytics(evidence_store.native),
        ),
        # The 200 path looks up the trace row in Postgres; this test has no DB.
        patch("tracer.views.observation_span.trace_row_metadata", return_value=None),
    ):
        response = unwrap(ObservationSpanView.retrieve)(
            ObservationSpanView(), request, pk=_span_id(TAGS[trace], index)
        )

    assert response.status_code == status_code, response.data
    _assert_no_evidence(response.data)
    if expected_code is not None:
        assert response.data["code"] == expected_code
    if status_code == 200:
        span = response.data["result"]["observation_span"]
        assert span["metadata"] == KEPT_NONSPAN
        assert span["span_events"] == KEPT_EVENTS
        assert span["span_attributes"] == _merged_kept(index)


@pytest.mark.integration
def test_voice_call_detail_at_the_span_cap_serves_no_evidence(
    evidence_store, monkeypatch
):
    from tracer.views.trace import TraceView

    trace_id = evidence_store.traces["capped"]
    detail = _READ_TRACE_DETAIL(
        analytics=_NativeAnalytics(evidence_store.native),
        project_ids=[PROJECT_ID],
        trace_id=trace_id,
        include_annotations=False,
    )
    assert len(detail.spans) == SPAN_CAP
    monkeypatch.setattr(
        "tracer.views.trace._simulation_context_for_voice_call", lambda **_: {}
    )
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.trace_row_metadata", lambda *_: None
    )
    # Voice detail reads require a request organization; the simulation
    # context that uses it is stubbed above.
    request = SimpleNamespace(
        validated_query_data={"project_id": PROJECT_ID},
        organization=SimpleNamespace(id="org-files-read"),
        user=None,
    )

    response = TraceView()._voice_call_detail_clickhouse(request, trace_id, detail, [])

    assert response.status_code == 200, response.data
    result = response.data["result"]
    spans = result["observation_span"]
    assert sorted(_span_index(span["id"]) for span in spans) == list(range(SPAN_CAP))
    for span in spans:
        index = _span_index(span["id"])
        assert span["span_attributes"] == _merged_kept(index), index
        assert span["metadata"] == KEPT_NONSPAN, index
    assert result["call_metadata"] == KEPT_NONSPAN
    _assert_no_evidence(result)


@pytest.mark.integration
def test_span_conversions_and_eval_loader_serve_no_evidence_at_the_span_cap(
    evidence_store,
):
    from model_hub.views.separate_evals import _chspan_to_eval_playground_view
    from tracer.services.clickhouse.v2.eval_loader import (
        eval_read_source,
        filter_observation_spans_by_trace,
        get_observation_span,
    )
    from tracer.utils.replay_session import _chspan_to_legacy_dict

    reader = _reader(evidence_store.http)
    trace_id = evidence_store.traces["capped"]
    spans = reader.list_by_trace(trace_id, project_id=PROJECT_ID)
    assert sorted(_span_index(span.id) for span in spans) == list(range(SPAN_CAP))
    for span in spans:
        index = _span_index(span.id)
        served = CHSpanReader.to_django_dict(span)
        assert served["metadata"] == KEPT_NONSPAN, index
        assert served["span_attributes"] == _merged_kept(index), index
        source = chspan_to_annotation_source_dict(span)
        assert source["metadata"] == KEPT_NONSPAN, index
        assert source["events"] == KEPT_EVENTS, index
        assert source["resource_attributes"] == KEPT_NONSPAN, index
        assert source["span_attributes"] == _merged_kept(index), index
        view = _chspan_to_eval_playground_view(span)
        assert view.metadata == KEPT_NONSPAN, index
        assert view.resource_attributes == KEPT_NONSPAN, index
        legacy = _chspan_to_legacy_dict(span)
        assert legacy["span_attributes"] == _span_kept(index), index
        assert legacy["eval_attributes"] == KEPT_ATTRIBUTES, index
        _assert_no_evidence([served, source, vars(view), legacy])

    last = _span_id(TAGS["capped"], SPAN_CAP - 1)
    with (
        patch("tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)),
        eval_read_source("clickhouse"),
    ):
        heavy = filter_observation_spans_by_trace(
            trace_id, project_id=PROJECT_ID, include_heavy=True
        )
        # The lean read first, then the heavy columns of every span.
        lean_then_heavy = filter_observation_spans_by_trace(
            trace_id,
            project_id=PROJECT_ID,
            heavy_span_ids={span.id for span in spans},
        )
        single = get_observation_span(last, project_id=PROJECT_ID)

    for loaded, count in (
        (heavy, SPAN_CAP),
        (lean_then_heavy, SPAN_CAP),
        ([single], 1),
    ):
        assert len(loaded) == count
        for obj in loaded:
            index = _span_index(obj.id)
            assert obj.metadata == KEPT_NONSPAN, index
            assert obj.span_events == KEPT_EVENTS, index
            assert obj.resource_attributes == KEPT_NONSPAN, index
            assert obj.span_attributes == _merged_kept(index), index
            _assert_no_evidence(
                [
                    obj.metadata,
                    obj.span_events,
                    obj.resource_attributes,
                    obj.span_attributes,
                ]
            )


EXPORT_FIELDS = (
    "metadata",
    "span_attributes",
    "span_events",
    "resource_attrs",
    "eval_attributes",
    "attrs_string",
    "attributes_extra",
    "child_spans",
)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "roots",
    [
        pytest.param(CH_CHILD_TREE_TRACE_BATCH_SIZE, id="child-tree-batch"),
        pytest.param(CH_CHILD_TREE_TRACE_BATCH_SIZE + 1, id="child-tree-batch-plus-1"),
        pytest.param(CH_EXPORT_READ_BATCH_SIZE, id="read-batch"),
        pytest.param(CH_EXPORT_READ_BATCH_SIZE + 1, id="read-batch-plus-1"),
    ],
)
def test_dataset_export_cells_carry_no_evidence_at_each_read_batch(
    evidence_store, organization, workspace, user, observe_project, roots
):
    from model_hub.models.choices import (
        DatasetSourceChoices,
        DataTypeChoices,
        ModelTypes,
        SourceChoices,
    )
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from tracer.services.dataset_export_scope import export_scope
    from tracer.tasks.dataset import process_spans_chunk_task

    project_id = str(observe_project.id)
    org_id = str(organization.id)
    tag = "exp0"
    rows = []
    root_ids = []
    for root in range(roots):
        # Each root has its own trace and one child: the child-tree read
        # batches traces, the export read batches the roots.
        trace_id = str(uuid.uuid4())
        root_id = _span_id(tag, 2 * root)
        rows.append(_evidence_row(project_id, org_id, trace_id, tag, 2 * root))
        rows.append(
            _evidence_row(
                project_id, org_id, trace_id, tag, 2 * root + 1, parent=root_id
            )
        )
        root_ids.append(root_id)
    _insert(evidence_store.http, rows)
    dataset = Dataset.objects.create(
        id=uuid.uuid4(),
        name=f"Evidence export {roots}",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user=user,
    )
    columns = {
        field: Column.objects.create(
            id=uuid.uuid4(),
            name=field,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=dataset,
        )
        for field in EXPORT_FIELDS
    }
    mapping = [
        {"column_id": str(column.id), "column_name": field, "span_field": field}
        for field, column in columns.items()
    ]
    reader = _reader(evidence_store.http)

    with (
        patch("tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)),
        patch.object(
            CHSpanReader,
            "export_fields_by_ids",
            autospec=True,
            side_effect=CHSpanReader.export_fields_by_ids,
        ) as export_reads,
        patch.object(
            CHSpanReader,
            "child_tree_spans_by_trace_ids",
            autospec=True,
            side_effect=CHSpanReader.child_tree_spans_by_trace_ids,
        ) as tree_reads,
    ):
        result = process_spans_chunk_task.run_sync(
            root_ids,
            str(dataset.id),
            mapping,
            project_id,
            org_id,
            scope=export_scope(organization, workspace, user),
        )

    assert result == {"rows_created": roots, "cells_created": roots * len(mapping)}
    # Autospec records the reader as the first argument, the ids second.
    export_batches = [len(call.args[1]) for call in export_reads.call_args_list]
    assert export_batches == _batch_sizes(roots, CH_EXPORT_READ_BATCH_SIZE)
    tree_batches = [len(call.args[1]) for call in tree_reads.call_args_list]
    assert tree_batches == _batch_sizes(roots, CH_CHILD_TREE_TRACE_BATCH_SIZE)
    names = {str(column.id): field for field, column in columns.items()}
    ordered = list(Row.objects.filter(dataset=dataset).order_by("order"))
    assert len(ordered) == roots
    for position, row in enumerate(ordered):
        root_index, child_index = 2 * position, 2 * position + 1
        cells = {
            names[str(cell.column_id)]: json.loads(cell.value)
            for cell in Cell.objects.filter(dataset=dataset, row=row)
        }
        assert set(cells) == set(EXPORT_FIELDS)
        assert cells["metadata"] == KEPT_NONSPAN
        assert cells["span_attributes"] == _span_kept(root_index)
        assert cells["span_events"] == KEPT_EVENTS
        assert cells["resource_attrs"] == KEPT_NONSPAN
        assert cells["eval_attributes"] == KEPT_ATTRIBUTES
        assert cells["attrs_string"] == KEPT_STRING_ATTRIBUTES
        assert cells["attributes_extra"] == _extra_kept(root_index)
        [child] = cells["child_spans"]
        assert child["id"] == _span_id(tag, child_index)
        assert child["metadata"] == KEPT_NONSPAN
        assert child["span_attributes"] == _span_kept(child_index)
        assert child["span_events"] == KEPT_EVENTS
        _assert_no_evidence(cells)


# The read tool's default preview shows at most DEFAULT_AUX_MAX_CHARS of the
# metadata and events sections (its aux limit), head and tail beyond.
TOOL_SECTION_LIMIT = DEFAULT_AUX_MAX_CHARS


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("past", [0, 1], ids=["at-section-limit", "one-past"])
def test_read_trace_span_tool_sections_carry_no_evidence_at_their_limit(
    evidence_store, project, monkeypatch, past
):
    from ai_tools.base import ToolContext
    from ai_tools.registry import registry
    from tracer.models.trace import Trace

    empty = json.dumps({"kept": ""}, separators=(",", ":"))
    kept = {"kept": "v" * (TOOL_SECTION_LIMIT + past - len(empty))}
    text = json.dumps(kept, separators=(",", ":"), ensure_ascii=False)
    assert len(text) == TOOL_SECTION_LIMIT + past
    trace_id = str(uuid.uuid4())
    tag = "tool"
    row = _evidence_row(
        str(project.id),
        str(project.organization_id),
        trace_id,
        tag,
        0,
        metadata=kept,
    )
    _insert(evidence_store.http, [row])
    reader = _reader(evidence_store.http)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)
    )
    monkeypatch.setattr(
        Trace.objects, "get", Mock(return_value=SimpleNamespace(project_id=project.id))
    )
    context = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )

    result = registry.get("read_trace_span").run(
        {"trace_id": trace_id, "span_id": _span_id(tag, 0)}, context
    )

    assert not result.is_error, result.content
    shown = text
    if past:
        head = text[: TOOL_SECTION_LIMIT - 500]
        omitted = len(text) - (TOOL_SECTION_LIMIT - 100)
        shown = f"{head}\n\n... [{omitted} chars omitted] ...\n\n{text[-400:]}"
    # The tool frames each section as data (read_trace_span._frame_span_payload).
    framed = '<span_data field="{}" role="data-only">\n```\n{}\n```\n</span_data>'
    assert f"### Metadata\n\n{framed.format('metadata', shown)}" in result.content
    events = json.dumps(KEPT_EVENTS, separators=(",", ":"), ensure_ascii=False)
    assert f"### Events\n\n{framed.format('events', events)}" in result.content
    assert "files_read" not in result.content
    _assert_no_evidence(result.content)


# Every column of a span the dataset export can name that holds a map.
NESTED_EXPORT_CELLS = {
    "metadata": KEPT_NESTED_STORED,
    "resource_attrs": KEPT_NESTED_STORED,
    "span_events": KEPT_NESTED_EVENTS,
    "eval_attributes": KEPT_ATTRIBUTES,
    "attrs_string": {"fi.skill": LOAD, "kept": "value"},
    "attributes_extra": {**KEPT_NESTED_EXTRA, "eval_attributes": KEPT_ATTRIBUTES},
}
NESTED_EXPORT_COLUMNS = (
    "attributes_extra",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "metadata",
    "resource_attrs",
    "span_events",
)


@pytest.mark.integration
@pytest.mark.django_db
def test_a_file_read_key_nested_under_its_own_name_reaches_no_read_path(
    evidence_store, project, monkeypatch
):
    """A stored span holds the file-read key nested, under its own full name,
    below other keys in every column. Each read path drops it, and still
    serves the ordinary nested keys in other namespaces beside it."""
    from ai_tools.base import ToolContext
    from ai_tools.registry import registry
    from model_hub.views.separate_evals import _chspan_to_eval_playground_view
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2.eval_loader import (
        eval_read_source,
        filter_observation_spans_by_trace,
        get_observation_span,
    )
    from tracer.tasks.dataset import _export_span_field_value
    from tracer.utils.replay_session import _chspan_to_legacy_dict
    from tracer.views.observation_span import ObservationSpanView
    from tracer.views.trace import TraceView

    tag = TAGS["nested"]
    trace_id = str(uuid.uuid4())
    _insert(evidence_store.http, _trace_rows(trace_id, tag, range(2), nested=True))
    analytics = _NativeAnalytics(evidence_store.native)
    reader = _reader(evidence_store.http)
    served = []

    # Trace detail.
    with ExitStack() as stack:
        _patch_detail_read(stack)
        result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), trace_id, analytics)
    spans = list(_detail_spans(result))
    assert sorted(_span_index(span["id"]) for span in spans) == [0, 1]
    for span in spans:
        index = _span_index(span["id"])
        assert span["metadata"] == KEPT_NESTED_STORED, index
        assert span["span_events"] == KEPT_NESTED_EVENTS, index
        assert span["span_attributes"] == _nested_merged_kept(index), index
    assert result["trace"]["metadata"] == KEPT_NESTED_STORED
    served.append(result)

    # Span detail.
    projects = MagicMock()
    scope = projects.filter.return_value.values_list.return_value
    scope.__getitem__.return_value = [PROJECT_ID]
    configs = MagicMock()
    no_configs = configs.filter.return_value.select_related.return_value
    no_configs.__getitem__.return_value = []
    organization = SimpleNamespace(id=ORG_ID)
    request = SimpleNamespace(
        organization=organization,
        workspace=None,
        user=SimpleNamespace(organization=organization),
    )
    with (
        patch.object(Project, "no_workspace_objects", projects),
        patch.object(CustomEvalConfig, "no_workspace_objects", configs),
        patch(
            "tracer.views.observation_span.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        patch("tracer.views.observation_span.trace_row_metadata", return_value=None),
    ):
        response = unwrap(ObservationSpanView.retrieve)(
            ObservationSpanView(), request, pk=_span_id(tag, 1)
        )
    assert response.status_code == 200, response.data
    span = response.data["result"]["observation_span"]
    assert span["metadata"] == KEPT_NESTED_STORED
    assert span["span_events"] == KEPT_NESTED_EVENTS
    assert span["span_attributes"] == _nested_merged_kept(1)
    served.append(response.data)

    # Voice call detail.
    monkeypatch.setattr(
        "tracer.views.trace._simulation_context_for_voice_call", lambda **_: {}
    )
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.trace_row_metadata", lambda *_: None
    )
    detail = _READ_TRACE_DETAIL(
        analytics=analytics,
        project_ids=[PROJECT_ID],
        trace_id=trace_id,
        include_annotations=False,
    )
    voice_request = SimpleNamespace(
        validated_query_data={"project_id": PROJECT_ID},
        organization=SimpleNamespace(id="org-files-read"),
        user=None,
    )
    response = TraceView()._voice_call_detail_clickhouse(
        voice_request, trace_id, detail, []
    )
    assert response.status_code == 200, response.data
    voice = response.data["result"]
    assert len(voice["observation_span"]) == 2
    for span in voice["observation_span"]:
        index = _span_index(span["id"])
        assert span["span_attributes"] == _nested_merged_kept(index), index
        assert span["metadata"] == KEPT_NESTED_STORED, index
    assert voice["call_metadata"] == KEPT_NESTED_STORED
    served.append(voice)

    # Span conversions, replay, and the dataset export's cells, from a span
    # read back and from a row of its raw columns.
    spans = reader.list_by_trace(trace_id, project_id=PROJECT_ID)
    assert sorted(_span_index(span.id) for span in spans) == [0, 1]
    for span in spans:
        index = _span_index(span.id)
        django = CHSpanReader.to_django_dict(span)
        assert django["metadata"] == KEPT_NESTED_STORED, index
        assert django["span_events"] == KEPT_NESTED_EVENTS, index
        assert django["span_attributes"] == _nested_merged_kept(index), index
        source = chspan_to_annotation_source_dict(span)
        assert source["events"] == KEPT_NESTED_EVENTS, index
        assert source["resource_attributes"] == KEPT_NESTED_STORED, index
        assert source["span_attributes"] == _nested_merged_kept(index), index
        view = _chspan_to_eval_playground_view(span)
        assert view.metadata == KEPT_NESTED_STORED, index
        assert view.resource_attributes == KEPT_NESTED_STORED, index
        legacy = _chspan_to_legacy_dict(span)
        assert legacy["span_attributes"] == _nested_span_kept(index), index
        assert legacy["eval_attributes"] == KEPT_ATTRIBUTES, index
        served.extend([django, source, vars(view), legacy])
        row = {column: getattr(span, column) for column in NESTED_EXPORT_COLUMNS}
        expected = {**NESTED_EXPORT_CELLS, "span_attributes": _nested_span_kept(index)}
        for exported in (span, row):
            cells = {
                field: _export_span_field_value(exported, field) for field in expected
            }
            assert cells == expected, index
            served.append(cells)

    # The eval loader, heavy columns included.
    last = _span_id(tag, 1)
    with (
        patch("tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)),
        eval_read_source("clickhouse"),
    ):
        heavy = filter_observation_spans_by_trace(
            trace_id, project_id=PROJECT_ID, include_heavy=True
        )
        single = get_observation_span(last, project_id=PROJECT_ID)
    assert len(heavy) == 2
    for obj in [*heavy, single]:
        index = _span_index(obj.id)
        assert obj.metadata == KEPT_NESTED_STORED, index
        assert obj.span_events == KEPT_NESTED_EVENTS, index
        assert obj.resource_attributes == KEPT_NESTED_STORED, index
        assert obj.span_attributes == _nested_merged_kept(index), index
        served.append(
            [
                obj.metadata,
                obj.span_events,
                obj.resource_attributes,
                obj.span_attributes,
            ]
        )

    # The read tool.
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)
    )
    monkeypatch.setattr(
        Trace.objects, "get", Mock(return_value=SimpleNamespace(project_id=PROJECT_ID))
    )
    context = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )
    tool = registry.get("read_trace_span").run(
        {"trace_id": trace_id, "span_id": last}, context
    )
    assert not tool.is_error, tool.content
    # The tool frames each stored payload as data (``_frame_span_payload``).
    framed = '<span_data field="{}" role="data-only">\n```\n{}\n```\n</span_data>'
    for section, field, shown in (
        ("Metadata", "metadata", KEPT_NESTED_STORED),
        ("Events", "events", KEPT_NESTED_EVENTS),
    ):
        text = json.dumps(shown, separators=(",", ":"), ensure_ascii=False)
        assert f"### {section}\n\n{framed.format(field, text)}" in tool.content
    served.append(tool.content)

    # Each path above served OTHER_NESTED exactly; none served the path.
    _assert_no_evidence(served)


@pytest.mark.unit
@pytest.mark.parametrize("key", EVIDENCE_VALUE_KEYS)
def test_value_reads_refuse_evidence_keys_at_every_read_limit(key):
    from tracer.services.clickhouse.attribute_reads import ReservedAttributeKey
    from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

    def refused():
        return pytest.raises(
            ReservedAttributeKey, match=re.escape(RESERVED_KEY_MESSAGE)
        )

    executor = Mock()
    selector = AttributeReadSelector(executor)
    projects = [str(uuid.UUID(int=n + 1)) for n in range(ATTRIBUTE_READ_MAX_PROJECTS)]
    end = datetime.now(UTC)
    start = end - timedelta(days=1)

    # At each limit and one past it: past the value cap is a clamp, past the
    # page size is an error, and the key is refused before either.
    for max_values in (ATTRIBUTE_READ_MAX_VALUES, ATTRIBUTE_READ_MAX_VALUES + 1):
        with refused():
            selector.read_values(projects, key, max_values=max_values)
    for page_size in (
        ATTRIBUTE_VALUE_CURSOR_MAX_PAGE_SIZE,
        ATTRIBUTE_VALUE_CURSOR_MAX_PAGE_SIZE + 1,
    ):
        with refused():
            selector.read_value_cursor_page(
                projects, key, page_size=page_size, window_start=start, window_end=end
            )
    for horizon_days in (
        EXACT_ATTRIBUTE_DETAIL_HORIZON_DAYS,
        EXACT_ATTRIBUTE_DETAIL_HORIZON_DAYS + 1,
    ):
        with refused():
            read_exact_attribute_detail(
                project_id=projects[0],
                attribute_key=key,
                executor=executor,
                horizon_days=horizon_days,
            )
    # One project past the scope cap is refused before the key is read.
    with pytest.raises(IncompleteLatestStateReplay):
        selector.read_values(
            [*projects, str(uuid.UUID(int=ATTRIBUTE_READ_MAX_PROJECTS + 1))], key
        )
    executor.execute.assert_not_called()


@pytest.mark.unit
def test_value_key_checks_refuse_evidence_keys_at_the_key_byte_limit():
    from tracer.serializers.span_attributes import (
        SpanAttributeDetailQuerySerializer,
        SpanAttributeValuesQuerySerializer,
    )
    from tracer.services.clickhouse.attribute_reads import (
        InvalidAttributeKey,
        ReservedAttributeKey,
        validate_value_attribute_key,
    )
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
        compile_span_attribute_row_predicate,
    )
    from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

    at_limit = PREFIX + "x" * (ATTRIBUTE_KEY_MAX_UTF8_BYTES - len(PREFIX))
    past = at_limit + "x"
    neighbour_prefix = "fi.skill.files_reader."
    padding = ATTRIBUTE_KEY_MAX_UTF8_BYTES - len(neighbour_prefix)
    neighbour = neighbour_prefix + "x" * padding
    assert len(at_limit.encode()) == len(neighbour.encode())
    assert len(at_limit.encode()) == ATTRIBUTE_KEY_MAX_UTF8_BYTES
    project_id = str(uuid.uuid4())

    for serializer_class in (
        SpanAttributeValuesQuerySerializer,
        SpanAttributeDetailQuerySerializer,
    ):
        refused = serializer_class(data={"project_id": project_id, "key": at_limit})
        assert not refused.is_valid()
        assert refused.errors == {"key": [RESERVED_KEY_MESSAGE]}
        too_long = serializer_class(data={"project_id": project_id, "key": past})
        assert not too_long.is_valid()
        assert too_long.errors == {"key": ["Attribute key is too long"]}
        kept = serializer_class(data={"project_id": project_id, "key": neighbour})
        assert kept.is_valid(), kept.errors
    # The value list at its row limit, and one row past it.
    at_rows = SpanAttributeValuesQuerySerializer(
        data={
            "project_id": project_id,
            "key": at_limit,
            "limit": ATTRIBUTE_READ_MAX_VALUES,
        }
    )
    assert not at_rows.is_valid()
    assert at_rows.errors == {"key": [RESERVED_KEY_MESSAGE]}
    past_rows = SpanAttributeValuesQuerySerializer(
        data={
            "project_id": project_id,
            "key": at_limit,
            "limit": ATTRIBUTE_READ_MAX_VALUES + 1,
        }
    )
    assert not past_rows.is_valid()
    assert set(past_rows.errors) == {"key", "limit"}
    assert past_rows.errors["key"] == [RESERVED_KEY_MESSAGE]

    with pytest.raises(ReservedAttributeKey, match=re.escape(RESERVED_KEY_MESSAGE)):
        validate_value_attribute_key(at_limit)
    with pytest.raises(InvalidAttributeKey) as invalid:
        validate_value_attribute_key(past)
    assert not isinstance(invalid.value, ReservedAttributeKey)
    assert validate_value_attribute_key(neighbour) == neighbour

    with pytest.raises(
        UnsupportedFilterShapeError, match=re.escape(RESERVED_KEY_MESSAGE)
    ):
        compile_span_attribute_row_predicate(leaf(at_limit, op="contains", value="x"))
    with pytest.raises(UnsupportedFilterShapeError, match="Attribute key is too long"):
        compile_span_attribute_row_predicate(leaf(past, op="contains", value="x"))
    _sql, params = compile_span_attribute_row_predicate(
        leaf(neighbour, op="contains", value="x")
    )
    assert neighbour in params.values()


@pytest.mark.unit
@pytest.mark.parametrize("key", EVIDENCE_VALUE_KEYS)
def test_property_value_reader_refuses_evidence_keys_at_its_page_limit(key):
    from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

    limit = PROPERTY_CATALOG_VALUE_MAX_PAGE_SIZE

    def read(property_key, page_size, executor):
        reader = PropertyCatalogValueReader(
            executor, catalog_database="test_index", trace_execute=lambda *_: []
        )
        query = {"property_id": "custom_attribute:" + property_key, "source": "traces"}
        return reader.read_page(scope=SCOPE, query=query, page_size=page_size)

    executor = Executor([{"attribute_type": "string"}], [value_row(MARKER)])
    with pytest.raises(ValueError) as refused:
        read(key, limit, executor)
    assert str(refused.value) == RESERVED_KEY_MESSAGE
    with pytest.raises(ValueError, match="outside the property catalog limit"):
        read(key, limit + 1, executor)
    assert executor.calls == []
    # A neighbouring key at the limit is read with exactly one row past the page.
    neighbour = Executor([{"attribute_type": "string"}], [value_row("ok")])
    page = read("fi.skill.files_reader", limit, neighbour)
    assert [value.value for value in page.values] == ["ok"]
    assert neighbour.calls[1][1]["limit"] == limit + 1


# Sampling attribute keys hold 1 to 200 characters (sampling/policy.py).
SAMPLING_KEY_CHARS = 200


@pytest.mark.unit
@pytest.mark.parametrize("source", ["span", "resource", "metadata"])
def test_sampling_policy_refuses_evidence_keys_at_the_key_length_limit(source):
    from tracer.services.eval_tasks.sampling.policy import (
        InvalidSamplingPolicy,
        attribute,
    )
    from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

    at_limit = PREFIX + "x" * (SAMPLING_KEY_CHARS - len(PREFIX))
    for key in (at_limit, "fi.skill", "fi"):
        with pytest.raises(
            InvalidSamplingPolicy, match=re.escape(RESERVED_KEY_MESSAGE)
        ):
            attribute({"source": source, "key": key})
    with pytest.raises(
        InvalidSamplingPolicy,
        match=re.escape("Attribute keys must contain 1–200 characters."),
    ):
        attribute({"source": source, "key": at_limit + "x"})
    neighbour = "fi.skill.files_reader" + "x" * (SAMPLING_KEY_CHARS - 21)
    assert len(neighbour) == SAMPLING_KEY_CHARS
    assert attribute({"source": source, "key": neighbour}) == {
        "source": source,
        "key": neighbour,
    }


# The column-key bounds every list and export query shares (serializers/trace.py).
LIST_KEY_COUNT = 100
LIST_KEY_CHARS = 512
LIST_KEY_BYTES = 2_048
COUNT_MESSAGE = "Request at most 100 attribute keys (512 chars each)."
BYTES_MESSAGE = "Combined attribute keys must be at most 2048 UTF-8 bytes."


def _evidence_key(chars):
    return PREFIX + "x" * (chars - len(PREFIX))


def _filled_keys(total_bytes):
    """One evidence key at the per-key limit, then ordinary keys up to
    ``total_bytes`` in all."""
    keys = [_evidence_key(LIST_KEY_CHARS)]
    remaining = total_bytes - LIST_KEY_CHARS
    letter = ord("a")
    while remaining:
        size = min(LIST_KEY_CHARS, remaining)
        keys.append(chr(letter) * size)
        remaining -= size
        letter += 1
    return keys


LIST_KEY_CASES = {
    "count-at-limit": (
        [f"k{n:02d}" for n in range(LIST_KEY_COUNT - 1)] + [_evidence_key(24)],
        None,
    ),
    "count-past-limit": (
        [f"k{n:02d}" for n in range(LIST_KEY_COUNT)] + [_evidence_key(24)],
        COUNT_MESSAGE,
    ),
    "chars-at-limit": ([_evidence_key(LIST_KEY_CHARS)], None),
    "chars-past-limit": ([_evidence_key(LIST_KEY_CHARS + 1)], COUNT_MESSAGE),
    "bytes-at-limit": (_filled_keys(LIST_KEY_BYTES), None),
    "bytes-past-limit": (_filled_keys(LIST_KEY_BYTES + 1), BYTES_MESSAGE),
}


@pytest.mark.unit
@pytest.mark.parametrize(
    "serializer_class",
    [
        TraceObserveListQuerySerializer,
        TraceExportQuerySerializer,
        TraceVoiceCallListQuerySerializer,
        UsersQuerySerializer,
    ],
)
@pytest.mark.parametrize("case", LIST_KEY_CASES)
def test_list_queries_refuse_evidence_columns_at_their_key_bounds(
    serializer_class, case
):
    from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

    keys, bound_message = LIST_KEY_CASES[case]
    assert len(keys) == len(set(keys))
    serializer = serializer_class(
        data={"project_id": PROJECT_ID, "attribute_keys": json.dumps(keys)}
    )

    assert not serializer.is_valid()
    assert serializer.errors == {
        "attribute_keys": [bound_message or RESERVED_KEY_MESSAGE]
    }
    if bound_message is not None:
        expected_code = "attribute_keys_over_budget"
        assert serializer.errors["attribute_keys"][0].code == expected_code


@pytest.mark.unit
def test_users_view_returns_attribute_keys_over_budget_error_code():
    from types import SimpleNamespace

    from rest_framework.test import APIRequestFactory, force_authenticate

    from tracer.views.trace import UsersView

    keys = [f"k{n:03d}" for n in range(LIST_KEY_COUNT + 1)]
    factory = APIRequestFactory()
    request = factory.get(
        "/tracer/users/",
        {"project_id": PROJECT_ID, "attribute_keys": json.dumps(keys)},
    )
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    response = UsersView.as_view()(request)

    assert response.status_code == 400
    assert response.data["code"] == "attribute_keys_over_budget"
    assert response.data["details"]["attribute_keys"] == [COUNT_MESSAGE]


@pytest.mark.unit
def test_trace_list_merged_filter_keys_over_budget_returns_budget_code():
    from types import SimpleNamespace

    from tfc.utils.error_codes import get_error_message
    from tracer.views.trace import TraceView

    view = TraceView()
    validated_data = {
        "attribute_keys": tuple(f"k{n:03d}" for n in range(LIST_KEY_COUNT - 1)),
        "filters": [
            {
                "column_id": "extra_filter_a",
                "filter_config": {"col_type": "SPAN_ATTRIBUTE"},
            },
            {
                "column_id": "extra_filter_b",
                "filter_config": {"col_type": "SPAN_ATTRIBUTE"},
            },
        ],
        "page_number": 0,
        "page_size": 25,
    }
    response = view._list_traces_of_session_clickhouse(
        request=SimpleNamespace(user=None),
        project_id=PROJECT_ID,
        validated_data=validated_data,
        analytics=SimpleNamespace(),
    )

    assert response.status_code == 400
    assert response.data["code"] == "attribute_keys_over_budget"
    assert response.data["message"] == get_error_message("ATTRIBUTE_KEYS_OVER_BUDGET")


def _users_key_batch(extra):
    """Container keys and ordinary keys filling the users key batch, plus
    ``extra`` keys past it."""
    batch = users_list_manager._USER_LIST_ATTRIBUTE_KEY_BATCH_SIZE
    return ["fi", "fi.skill", "kept"] + [f"team{n}" for n in range(batch - 3 + extra)]


@pytest.mark.unit
@pytest.mark.parametrize("extra", [0, 1], ids=["key-batch", "key-batch-plus-1"])
def test_users_page_attributes_carry_no_evidence_at_the_page_limit(extra):
    limit = UsersQuerySerializer().fields["page_size"].max_value
    past = UsersQuerySerializer(data={"page_size": limit + 1})
    assert not past.is_valid()
    assert "page_size" in past.errors
    keys = _users_key_batch(extra)
    users = [f"00000000-0000-4000-8000-{n:012d}" for n in range(limit)]
    manager = users_list_manager.UsersListManager(
        organization_id="00000000-0000-4000-8000-000000000003",
        allowed_project_ids=[USERS_PROJECT],
        project_id=USERS_PROJECT,
        requested_columns=[],
        attribute_keys=keys,
    )

    def projected(uid, key, value, kind="json"):
        return {
            "end_user_id": uid,
            "attribute_key": key,
            "attribute_typed_values": [(kind, json.dumps(value))],
        }

    data = []
    for position, uid in enumerate(users):
        data.append(
            projected(
                uid,
                "fi",
                {"skill": {"files_read": {"text": MARKER}, **LOAD}, "n": position},
            )
        )
        data.append(projected(uid, "fi.skill", {"files_read": {"path": PATHS[0]}}))
        data.append(projected(uid, "kept", "value", "string"))
        for key in keys[3:]:
            data.append(projected(uid, key, f"{key}-{position}", "string"))

    with patch("tracer.services.users_list_manager.V2AnalyticsQueryService") as service:
        service.return_value.execute_ch_query.return_value = SimpleNamespace(data=data)
        attrs = manager._read_span_attributes(
            [{"end_user_id": uid} for uid in users], ReadDeadline.start(10_000)
        )
        queries = service.return_value.execute_ch_query.call_count

    batch = users_list_manager._USER_LIST_ATTRIBUTE_KEY_BATCH_SIZE
    assert queries == len(_batch_sizes(len(keys), batch))
    assert set(attrs) == set(users)
    for position, uid in enumerate(users):
        assert json.loads(attrs[uid]["fi"]) == {"skill": LOAD, "n": position}
        assert "fi.skill" not in attrs[uid]
        assert attrs[uid]["kept"] == "value"
        for key in keys[3:]:
            assert attrs[uid][key] == f"{key}-{position}"
    _assert_no_evidence(attrs)


@pytest.mark.unit
def test_session_list_page_at_its_size_limit_serves_no_evidence(monkeypatch):
    from tracer.serializers.trace_session import TraceSessionListQuerySerializer
    from tracer.views.trace_session import TraceSessionView

    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: False,
    )
    limit = TraceSessionListQuerySerializer().fields["page_size"].max_value
    at_limit = TraceSessionListQuerySerializer(data={"page_size": limit})
    at_limit.is_valid()
    assert "page_size" not in at_limit.errors
    past = TraceSessionListQuerySerializer(data={"page_size": limit + 1})
    assert not past.is_valid()
    assert "page_size" in past.errors

    view, request = _view_and_request()
    project_id = str(uuid.uuid4())
    sessions = [str(uuid.UUID(int=n + 1)) for n in range(limit)]
    start_time = datetime(2026, 7, 31, 12, 0)
    builder = MagicMock()
    builder.supports_candidate_first_page.return_value = False
    builder.supports_bounded_filter_scan.return_value = True
    builder.recommended_filter_classify_batch_size.return_value = 50
    builder.build_page_hydration_query.return_value = ("page hydration", {})
    builder.format_sessions.side_effect = lambda rows, columns: [
        dict(zip(columns, row, strict=True)) for row in rows
    ]
    # Evidence in every physical source of each root, and one bounded count
    # per session that must come back as that session's integer.
    builder.expand_page_attribute_rows.return_value = [
        {
            "session_id": session_id,
            "attrs_string": {
                "final_status": "Rejected",
                "fi.skill.files_read.text": MARKER,
                "fi.skill": json.dumps({"files_read": {"content": MARKER}}),
            },
            "attrs_number": {UNMANAGED_COUNT_KEY: float(position + 1)},
            "attrs_bool": {"approved": 1},
            "span_attributes_raw": json.dumps(
                {
                    "structured": {"steps": [1, 2]},
                    "fi": {"skill": {"files_read": [{"text": PATHS[0]}]}},
                }
            ),
        }
        for position, session_id in enumerate(sessions)
    ]
    hydrated_rows = [
        {
            "session_id": session_id,
            "session_start": start_time,
            "session_end": start_time,
            "duration": 0,
            "total_cost": 0,
            "total_tokens": 0,
            "traces_count": 1,
            "first_message": "first",
            "last_message": "last",
        }
        for session_id in sessions
    ]
    analytics = MagicMock()

    def _execute(query, _params, **_kwargs):
        if query == "page hydration":
            return SimpleNamespace(data=hydrated_rows)
        raise AssertionError(f"unexpected broad ClickHouse query: {query}")

    analytics.execute_ch_query.side_effect = _execute
    view._fetch_session_names = MagicMock(return_value={})
    view._fetch_end_user_info = MagicMock(return_value={})
    bounded = _bounded_page(
        rows=[
            {"session_id": session_id, "start_time": start_time}
            for session_id in sessions
        ],
        has_more=True,
        total_rows_lower_bound=limit + 1,
    )

    with (
        patch(
            "tracer.views.trace_session.SessionListQueryBuilderV2",
            _builder_class_mock(return_value=builder),
        ),
        patch(
            "tracer.views.trace_session.read_bounded_filter_page",
            return_value=bounded,
        ),
        patch(
            "tracer.views.trace_session.AnnotationsLabels.objects.filter",
            return_value=[],
        ),
    ):
        status, payload = TraceSessionView._list_sessions_clickhouse(
            view,
            request,
            project_id=project_id,
            project=None,
            analytics=analytics,
            validated_data={
                "filters": [_attribute_filter()],
                "sort_params": [],
                "page_number": 0,
                "page_size": limit,
            },
        )

    assert status == "ok"
    table = {entry["session_id"]: entry for entry in payload["table"]}
    assert len(payload["table"]) == limit
    assert set(table) == set(sessions)
    for position, session_id in enumerate(sessions):
        entry = table[session_id]
        assert entry["final_status"] == "Rejected"
        assert entry["approved"] is True
        assert entry["structured"] == {"steps": [1, 2]}
        for key in ("fi", "fi.skill", "fi.skill.files_read.text"):
            assert key not in entry
        assert entry[UNMANAGED_COUNT_KEY] == position + 1
        assert type(entry[UNMANAGED_COUNT_KEY]) is int
    _assert_no_evidence(payload)


# The cache version whose dashboard snapshots could still hold evidence values
# as series labels: the refusal raised the version past it.
PRE_REFUSAL_CACHE_VERSION = 5


@pytest.mark.unit
def test_dashboard_snapshots_cached_before_the_refusal_are_never_read_back():
    from django.core.cache import cache

    from tracer.services.exact_aggregation_cache import (
        _CACHE_VERSION,
        SOURCE_SCOPED_DASHBOARD_NAMESPACE,
        read_exact_snapshot,
        snapshot_cache_key,
    )

    namespace = SOURCE_SCOPED_DASHBOARD_NAMESPACE
    breakdown = {"name": "fi.skill.files_read.text", "type": "custom_attribute"}
    query_config = {"metrics": [], "filters": [], "breakdowns": [breakdown]}
    identity = {"workspace_id": str(uuid.uuid4()), "query_config": query_config}
    current = snapshot_cache_key(namespace, identity)
    previous = current.replace(
        f":v{_CACHE_VERSION}:", f":v{PRE_REFUSAL_CACHE_VERSION}:", 1
    )
    # The cache has no entry-size limit; the stale entry holds one labelled
    # series point per value a value read can serve.
    payload = {
        "metrics": [
            {
                "id": "latency",
                "series": [
                    {
                        "time": "2026-08-01T00:00:00+00:00",
                        "value": float(position),
                        "label": f"{MARKER}-{position}",
                    }
                    for position in range(ATTRIBUTE_READ_MAX_VALUES)
                ],
                "query_complete": True,
                "query_status": "complete",
            }
        ],
        "query_complete": True,
        "query_status": "complete",
    }
    cache.set(
        previous,
        {
            "v": PRE_REFUSAL_CACHE_VERSION,
            "completed_at": "2026-08-01T00:00:00+00:00",
            "payload": payload,
        },
        timeout=300,
    )
    try:
        assert read_exact_snapshot(namespace, identity) is None
        # A snapshot written under the current version is still served.
        neutral = {"metrics": [], "query_complete": True}
        cache.set(
            current,
            {
                "v": _CACHE_VERSION,
                "completed_at": "2026-08-01T00:00:00+00:00",
                "payload": neutral,
            },
            timeout=300,
        )
        served = read_exact_snapshot(namespace, identity)
        assert served["metrics"] == [] and served["query_cached"] is True
    finally:
        cache.delete(previous)
        cache.delete(current)


CONCURRENT_BASE = trace_detail_reads._CONTENT_BATCH_SIZE
CONCURRENT_BATCH = 100
CONCURRENT_BATCHES = 4
CONCURRENT_READERS = 4
CONCURRENT_BARRIER_TIMEOUT = 120


@pytest.mark.integration
def test_concurrent_readers_see_whole_batches_and_no_evidence(evidence_store):
    from tracer.services.clickhouse.attribute_reads import ReservedAttributeKey

    trace_id = str(uuid.uuid4())
    tag = TAGS["concurrent"]
    _insert(evidence_store.http, _trace_rows(trace_id, tag, range(CONCURRENT_BASE)))
    final = CONCURRENT_BASE + CONCURRENT_BATCH * CONCURRENT_BATCHES
    whole_batches = {
        CONCURRENT_BASE + CONCURRENT_BATCH * n for n in range(CONCURRENT_BATCHES + 1)
    }
    stop = threading.Event()
    writer_done = threading.Event()
    errors = []
    seen = {position: [] for position in range(CONCURRENT_READERS)}
    barriers = [
        threading.Barrier(CONCURRENT_READERS + 1) for _ in range(CONCURRENT_BATCHES)
    ]

    def abort_barriers():
        for barrier in barriers:
            barrier.abort()

    def detail_count(analytics):
        result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), trace_id, analytics)
        spans = list(_detail_spans(result))
        for span in spans:
            index = _span_index(span["id"])
            assert span["metadata"] == KEPT_NONSPAN, index
            assert span["span_attributes"] == _merged_kept(index), index
        _assert_no_evidence(result)
        return len(spans)

    def attribute_count(reader, values):
        spans = reader.list_by_trace(trace_id, project_id=PROJECT_ID)
        for span in spans:
            source = chspan_to_annotation_source_dict(span)
            assert source["span_attributes"] == _merged_kept(_span_index(span.id))
            _assert_no_evidence(source)
        for key in EVIDENCE_VALUE_KEYS:
            with pytest.raises(ReservedAttributeKey):
                values.read_values([PROJECT_ID], key)
        return len(spans)

    def wait_for_phase(barrier):
        try:
            barrier.wait(timeout=CONCURRENT_BARRIER_TIMEOUT)
        except threading.BrokenBarrierError:
            if stop.is_set():
                return False
            raise
        return True

    def read(position):
        # One client per thread: neither driver runs concurrent queries.
        try:
            with ExitStack() as clients:
                http = _open_ch_test_http_client(database=evidence_store.database)
                clients.callback(http.close)
                native = _open_ch_test_native_client(database=evidence_store.database)
                clients.callback(native.disconnect)
                analytics = _NativeAnalytics(native)
                reader = _reader(http)
                values = AttributeReadSelector(Mock())
                for barrier in barriers:
                    seen[position].append(detail_count(analytics))
                    seen[position].append(attribute_count(reader, values))
                    # Released with the writer, which inserts the next batch
                    # while this reader reads again.
                    if not wait_for_phase(barrier):
                        return
                while not writer_done.wait(timeout=1):
                    if stop.is_set():
                        return
                seen[position].append(detail_count(analytics))
                seen[position].append(attribute_count(reader, values))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
            abort_barriers()

    def write():
        try:
            for batch, barrier in enumerate(barriers):
                if not wait_for_phase(barrier):
                    return
                first = CONCURRENT_BASE + batch * CONCURRENT_BATCH
                _insert(
                    evidence_store.http,
                    _trace_rows(trace_id, tag, range(first, first + CONCURRENT_BATCH)),
                )
            writer_done.set()
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
            abort_barriers()

    with ExitStack() as stack:
        _patch_detail_read(stack)
        readers = [
            threading.Thread(target=read, args=(position,), daemon=True)
            for position in range(CONCURRENT_READERS)
        ]
        writer = threading.Thread(target=write, daemon=True)
        for thread in readers:
            thread.start()
        writer.start()
        writer.join(timeout=120)
        stop.set()
        for barrier in barriers:
            barrier.abort()
        for thread in readers:
            thread.join(timeout=300)

    assert not errors, errors
    assert not writer.is_alive()
    assert not any(thread.is_alive() for thread in readers)
    assert any(count < final for counts in seen.values() for count in counts)
    for position, counts in seen.items():
        assert counts, position
        # Every read sees whole insert batches, never fewer spans than the
        # reader saw before, and the last read sees every batch.
        assert set(counts) <= whole_batches, (position, counts)
        assert counts == sorted(counts), (position, counts)
        assert counts[-2:] == [final, final], (position, counts)
