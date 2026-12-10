"""File evidence keeps bounded integers, never names or emitter strings."""

import json
import uuid
from contextlib import ExitStack
from dataclasses import replace
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
)
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.services.clickhouse.v2.adapter import adapt
from tracer.services.clickhouse.v2.span_reader import (
    chspan_to_annotation_source_dict,
    merge_span_attributes,
)
from tracer.services.simulation_recordings import PageRecordingGate, span_call_links
from tracer.tests.test_simulation_call_recordings import (
    METADATA_LINK_FORMS,
    _metadata_link,
    ch_span,
    linked_call,
)
from tracer.tests.test_voice_expected_source import CHILD, ROOT, render_call
from tracer.tests.test_voice_expected_source import span as voice_span
from tracer.utils.otel import (
    _convert_single_span,
    convert_otel_span_to_observation_span,
)
from tracer.utils.otlp_file_evidence import sanitize_otlp_json
from tracer.utils.skill_files_read import (
    DROPPED_COUNT_KEY,
    ORDINAL_KEY,
    UNMANAGED_COUNT_KEY,
    nonspan_attributes,
    sanitize_skill_files_read,
)
from tracer.utils.trace_ingestion import _convert_span_attributes, _parse_otel_request

PATHS = ["/Users/example/private/notes.md", "C:\\private\\notes.md", "refs/api.md"]


def test_namespace_is_allowlisted_without_changing_other_attributes():
    load = {"fi.skill.load.root_file": True}
    assert sanitize_skill_files_read(load) is load
    evidence = {
        ORDINAL_KEY: list(range(32)),
        UNMANAGED_COUNT_KEY: 2,
        DROPPED_COUNT_KEY: 0,
    }
    unknown = {
        "fi.skill.files_read": {"path": PATHS[0]},
        "fi.skill.files_read.name": PATHS[0],
        "fi.skill.files_read.ordinal.0": PATHS[0],
    }
    result = sanitize_skill_files_read({**load, **evidence, **unknown})
    assert result == {**load, **evidence}


@pytest.mark.parametrize(
    "bad",
    [[0, v] for v in [*PATHS, "1", True, -1, 1.0, 1_000_000]]
    + [list(range(33)), "[1]", {"0": 1}, 0, None],
)
def test_invalid_batch_is_dropped_without_losing_counts(bad):
    assert sanitize_skill_files_read({ORDINAL_KEY: bad, UNMANAGED_COUNT_KEY: 3}) == {
        UNMANAGED_COUNT_KEY: 3
    }


@pytest.mark.parametrize("bad", [True, -1, 2**31, "1", 1.5, *PATHS])
def test_invalid_counts_are_not_kept(bad):
    counts = {UNMANAGED_COUNT_KEY: bad, DROPPED_COUNT_KEY: bad}
    assert sanitize_skill_files_read(counts) == {}


@pytest.mark.parametrize(
    "fields", [("arrayValue", "intValue"), ("array_value", "int_value")]
)
def test_otlp_preserves_integer_type_before_sanitizing(fields):
    array, integer = fields

    def convert(item):
        return _convert_span_attributes(
            [
                {"key": ORDINAL_KEY, "value": {array: {"values": [item]}}},
                {"key": UNMANAGED_COUNT_KEY, "value": {integer: "3"}},
                {"key": "fi.skill.files_read.name", "value": {"stringValue": PATHS[0]}},
            ]
        )

    assert convert({integer: "2"}) == {ORDINAL_KEY: [2], UNMANAGED_COUNT_KEY: 3}
    assert convert({"stringValue": "2"}) == {UNMANAGED_COUNT_KEY: 3}


@pytest.mark.parametrize("camel", [False, True])
def test_json_queue_drops_rejected_evidence_and_nonspan_attributes(camel):
    resource_key, scope_key, array, integer = (
        ("resourceSpans", "scopeSpans", "arrayValue", "intValue")
        if camel
        else ("resource_spans", "scope_spans", "array_value", "int_value")
    )
    valid = {"key": ORDINAL_KEY, "value": {array: {"values": [{integer: "2"}]}}}
    private = {"key": "fi.skill.files_read.path", "value": {"string_value": PATHS[0]}}
    invalid = {"key": DROPPED_COUNT_KEY, "value": {integer: "0", "extra": PATHS[0]}}
    attrs = [valid, private, invalid]
    event = {"attributes": attrs}
    span = {"attributes": attrs, "events": [event], "links": [dict(event)]}
    scope = {"scope": dict(event), "spans": [span]}
    resource = {"resource": dict(event), scope_key: [scope]}
    payload = sanitize_otlp_json({resource_key: [resource]})
    assert PATHS[0] not in json.dumps(payload)
    assert span["attributes"] == [valid]
    for owner in (event, span["links"][0], resource["resource"], scope["scope"]):
        assert owner["attributes"] == []


def test_worker_strips_file_namespace_from_old_queued_resources_and_events():
    attrs = [
        {"key": UNMANAGED_COUNT_KEY, "value": {"int_value": "2"}},
        {"key": "fi.skill.files_read.sha256", "value": {"string_value": PATHS[0]}},
        {"key": "normal", "value": {"string_value": "kept"}},
    ]
    resource = {
        "resource": {"attributes": attrs},
        "scope_spans": [{"spans": [{"events": [{"attributes": attrs}]}]}],
    }
    [span] = _parse_otel_request({"resource_spans": [resource]})
    assert span["resource"]["attributes"] == {"normal": "kept"}
    assert span["events"][0]["attributes"] == {"normal": "kept"}


def _stored(attributes):
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "name": "skill.load",
        "scope": {"name": "futureagi.skills"},
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": "UNSET",
        "attributes": attributes,
    }
    org = "11111111-1111-4111-8111-111111111111"
    project = SimpleNamespace(
        id="44444444-4444-4444-8444-444444444444", trace_type="observe"
    )
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        row = _convert_single_span(span, {("test", org, "observe"): project}, {}, org)[
            "observation_span"
        ]
    ch = adapt({**row, "project_id": project.id})
    return row, ch


@pytest.mark.parametrize("as_text", [False, True])
def test_historical_attributes_are_scrubbed_before_copy_and_display(as_text):
    from tracer.services.clickhouse.v2.backfill import _dead_letter_payload

    old = {
        "fi.skill.files_read.sha256": PATHS[0],
        ORDINAL_KEY: [1],
        UNMANAGED_COUNT_KEY: 2,
    }
    expected = {ORDINAL_KEY: [1], UNMANAGED_COUNT_KEY: 2}
    source = json.dumps(old) if as_text else old
    fields = {
        "span_attributes": source,
        "eval_attributes": source,
        "resource_attributes": source,
        "span_events": [{"attributes": source}],
    }
    assert json.loads(_dead_letter_payload(fields)) == {
        "span_attributes": expected,
        "eval_attributes": expected,
        "resource_attributes": {},
        "span_events": [{"attributes": {}}],
    }
    serializer = ObservationSpanSerializer()
    for span_attrs in (source, {}):
        obj = SimpleNamespace(span_attributes=span_attrs, eval_attributes=source)
        assert serializer.get_span_attributes(obj) == expected
    row, _ = _stored({})
    ch = adapt(
        {
            **row,
            "project_id": "44444444-4444-4444-8444-444444444444",
            **fields,
        }
    )
    assert json.loads(ch.resource_attrs) == {}
    assert json.loads(ch.span_events) == [{"attributes": {}}]
    extra = json.loads(ch.attributes_extra)
    assert extra["eval_attributes"] == expected
    assert extra[ORDINAL_KEY] == [1]
    assert "fi.skill.files_read.sha256" not in ch.attrs_string
    merged = merge_span_attributes(
        {"fi.skill.files_read.sha256": PATHS[0]},
        {UNMANAGED_COUNT_KEY: 2.0},
        {},
        {ORDINAL_KEY: [1], "eval_attributes": source},
    )
    assert merged == {**expected, "eval_attributes": expected}


@pytest.mark.parametrize("path", PATHS)
def test_only_contract_values_reach_storage(path):
    row, ch = _stored(
        {
            ORDINAL_KEY: [2, 0],
            UNMANAGED_COUNT_KEY: 1,
            "fi.skill.files_read.path": path,
        }
    )
    assert row["span_attributes"][ORDINAL_KEY] == [2, 0]
    assert json.loads(ch.attributes_extra)[ORDINAL_KEY] == [2, 0]
    assert ch.attrs_number[UNMANAGED_COUNT_KEY] == 1
    for attrs in (row["span_attributes"], row["eval_attributes"], ch.attrs_string):
        assert "fi.skill.files_read.path" not in attrs


def test_single_span_conversion_keeps_only_contract_values():
    # A text-form batch is not evidence even though it decodes to a valid one,
    # and a JSON value that decodes into the namespace is checked again.
    attributes = {
        ORDINAL_KEY: "[1]",
        UNMANAGED_COUNT_KEY: 2,
        "fi.skill.files_read.path": PATHS[0],
        "fi.skill": json.dumps({"files_read": {"path": PATHS[0]}}),
    }
    private = {"fi.skill.files_read.path": PATHS[0], "normal": "kept"}
    span = {
        "span_id": "03" * 8,
        "trace_id": "04" * 16,
        "name": "skill.load",
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": "UNSET",
        "attributes": attributes,
        "resource": {"attributes": private},
        # No instrumentation scope: no profile filters these events first.
        "events": [{"name": "read", "attributes": private}],
    }
    project = SimpleNamespace(
        id="44444444-4444-4444-8444-444444444444", trace_type="observe"
    )
    with (
        patch("tracer.utils.otel.get_or_create_project", return_value=project),
        patch("tracer.utils.otel.get_or_create_project_version", return_value=None),
        patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0),
    ):
        converted = convert_otel_span_to_observation_span(
            span, organization_id="11111111-1111-4111-8111-111111111111"
        )
    row = converted["observation_span"]
    assert row["resource_attributes"] == {"normal": "kept"}
    assert row["span_events"] == [{"name": "read", "attributes": {"normal": "kept"}}]
    for attrs in (row["span_attributes"], row["eval_attributes"]):
        assert attrs[UNMANAGED_COUNT_KEY] == 2
        assert ORDINAL_KEY not in attrs and "fi.skill" not in attrs
        assert PATHS[0] not in json.dumps(attrs, default=str)


def test_doubly_encoded_rows_are_read_like_the_call_link_resolver():
    # A row held as quoted JSON text (a String column read through
    # toJSONString) is decoded twice at every boundary, then scrubbed.
    old = {"fi.skill.files_read.sha256": PATHS[0], ORDINAL_KEY: [1], "kept": "value"}
    quoted = json.dumps(json.dumps(old))
    expected = {ORDINAL_KEY: [1], "kept": "value"}
    obj = SimpleNamespace(span_attributes=quoted, eval_attributes=quoted)
    assert ObservationSpanSerializer().get_span_attributes(obj) == expected
    assert nonspan_attributes(quoted) == {"kept": "value"}
    merged = merge_span_attributes({}, {}, {}, {"eval_attributes": quoted})
    assert merged == {"eval_attributes": expected}


@pytest.mark.django_db
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("form", METADATA_LINK_FORMS)
def test_a_quoted_text_call_link_in_eval_attributes_outlives_the_sanitizer(
    organization, workspace, form, level
):
    # eval_attributes held as quoted JSON text (a String column read through
    # toJSONString): the file evidence goes, the call link stays, and the
    # recording gate still withholds the run's recordings.
    call = linked_call(organization, workspace, level)
    link = _metadata_link(form, call.id)
    stored = {**link, "fi.skill.files_read.sha256": PATHS[0], ORDINAL_KEY: [1]}
    quoted = json.dumps(json.dumps(stored))

    attributes = merge_span_attributes(
        {"eval_attributes": quoted, "recording_url": RECORDING_URL}, {}, {}, {}
    )

    assert attributes["eval_attributes"] == {**link, ORDINAL_KEY: [1]}
    assert PATHS[0] not in json.dumps(attributes)
    links, _ = span_call_links(attributes)
    assert str(call.id) in links
    gate = PageRecordingGate(organization, [attributes])
    assert gate.withholds(attributes)


# Historical rows still held under the old evidence names, as the remaining
# read paths find them. A span attribute map keeps the bounded ordinal; a
# metadata, resource or event map keeps no key of the namespace at all.
OLD_EVIDENCE = {
    "fi.skill.files_read.sha256": PATHS[0],
    ORDINAL_KEY: [1],
    "kept": "value",
}
KEPT_ATTRIBUTES = {ORDINAL_KEY: [1], "kept": "value"}
KEPT_NONSPAN = {"kept": "value"}
# The same map held as quoted JSON text (a String column read through
# toJSONString), as the call-link resolver reads it.
QUOTED = json.dumps(json.dumps(OLD_EVIDENCE))
QUOTED_EVENTS = json.dumps([{"name": "read", "attributes": QUOTED}])
KEPT_EVENTS = [{"name": "read", "attributes": KEPT_NONSPAN}]


def _evidence_span():
    """A ClickHouse span row with the old evidence in every column a read path
    returns: the typed map, the overflow, ``eval_attributes`` as quoted text,
    the metadata, the resource attributes and the events."""
    return replace(
        ch_span(
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            {"fi.skill.files_read.sha256": PATHS[0], "kept": "value"},
            QUOTED,
            extra=json.dumps(
                {
                    "eval_attributes": QUOTED,
                    ORDINAL_KEY: [1],
                    "fi.skill.files_read.name": PATHS[0],
                }
            ),
        ),
        span_events=QUOTED_EVENTS,
        resource_attrs=QUOTED,
    )


def test_dataset_cells_from_spans_do_not_carry_file_evidence():
    from tracer.tasks.dataset import _export_span_field_value

    ch = _evidence_span()
    row = {
        "attributes_extra": ch.attributes_extra,
        "attrs_string": ch.attrs_string,
        "metadata": ch.metadata,
        "resource_attrs": ch.resource_attrs,
        "span_events": ch.span_events,
    }
    expected = {
        "eval_attributes": KEPT_ATTRIBUTES,
        "span_attributes": KEPT_ATTRIBUTES,
        "metadata": KEPT_NONSPAN,
        "span_events": KEPT_EVENTS,
    }
    # A CHSpan is read by ``_chspan_field_value``, a dict row by its own branch.
    for source in (ch, row):
        for field, kept in expected.items():
            assert _export_span_field_value(source, field) == kept, (source, field)
    assert _export_span_field_value(row, "resource_attributes") == KEPT_NONSPAN


def test_dataset_cells_named_after_a_raw_column_do_not_carry_file_evidence():
    # A mapping may name any column its read returns, not only the allow-listed
    # field names: the typed maps, the overflow JSON and the resource JSON hold
    # the same evidence as ``span_attributes`` does.
    from tracer.tasks.dataset import _export_span_field_value

    ch = replace(
        _evidence_span(),
        attrs_number={"fi.skill.files_read.size": 12.0, "kept": 1.0},
        attrs_bool={"fi.skill.files_read.flag": 1, "kept": 1},
    )
    row = {
        field: getattr(ch, field)
        for field in (
            "attributes_extra",
            "attrs_string",
            "attrs_number",
            "attrs_bool",
            "resource_attrs",
        )
    }
    expected = {
        "attributes_extra": {"eval_attributes": KEPT_ATTRIBUTES, ORDINAL_KEY: [1]},
        "attrs_string": {"kept": "value"},
        "attrs_number": {"kept": 1.0},
        "attrs_bool": {"kept": 1},
        "resource_attrs": KEPT_NONSPAN,
    }
    for source in (ch, row):
        for field, kept in expected.items():
            value = _export_span_field_value(source, field)
            assert value == kept, (source, field)
            assert PATHS[0] not in json.dumps(value)


def test_django_dict_and_playground_view_do_not_carry_file_evidence():
    from model_hub.views.separate_evals import _chspan_to_eval_playground_view
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    span = _evidence_span()

    assert CHSpanReader.to_django_dict(span)["metadata"] == KEPT_NONSPAN
    view = _chspan_to_eval_playground_view(span)
    assert view.metadata == KEPT_NONSPAN
    assert view.resource_attributes == KEPT_NONSPAN


def test_trace_detail_metadata_does_not_carry_file_evidence():
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        retrieve_trace_detail_ch,
    )
    from tracer.tests.test_ch25_trace_detail_v2 import (
        _FakeAnalytics,
        _patch_v2_pg,
        _root_span_row,
    )

    analytics = _FakeAnalytics(
        project_rows=[{"project_id": "P1"}],
        span_rows=[_root_span_row(metadata_json=QUOTED)],
    )
    with ExitStack() as stack:
        _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
        result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

    span = result["observation_spans"][0]["observation_span"]
    assert span["metadata"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(result, default=str)


def test_span_detail_metadata_does_not_carry_file_evidence():
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
    from tracer.tests.test_ch25_trace_detail_v2 import _root_span_row
    from tracer.views.observation_span import ObservationSpanView

    detail = TraceDetailRead(
        project_id="P1",
        spans=(_root_span_row(project_id="P1", metadata_json=QUOTED),),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=0.0,
    )
    project_manager = MagicMock()
    project_manager.filter.return_value.values_list.return_value.__getitem__.return_value = [
        "P1"
    ]
    request = SimpleNamespace(
        organization=SimpleNamespace(id="ORG1"),
        workspace=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="ORG1")),
    )

    with (
        patch.object(Project, "no_workspace_objects", project_manager),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.read_span_detail",
            return_value=detail,
        ),
    ):
        response = unwrap(ObservationSpanView.retrieve)(
            ObservationSpanView(), request, pk="S1"
        )

    assert response.status_code == 200
    span = response.data["result"]["observation_span"]
    assert span["metadata"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(span, default=str)


def test_annotation_source_dict_does_not_carry_file_evidence():
    source = chspan_to_annotation_source_dict(_evidence_span())

    assert source["metadata"] == KEPT_NONSPAN
    assert source["events"] == KEPT_EVENTS
    assert source["resource_attributes"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(source, default=str)


def test_eval_loader_span_does_not_carry_file_evidence():
    from tracer.services.clickhouse.v2.eval_loader import _construct_from_chspan

    span = _construct_from_chspan(_evidence_span())

    assert span.metadata == KEPT_NONSPAN
    assert span.span_events == KEPT_EVENTS
    assert span.resource_attributes == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(span.span_attributes)


def test_voice_call_detail_does_not_carry_file_evidence(monkeypatch):
    root = {
        **voice_span(ROOT, kind="conversation"),
        "span_attributes": json.dumps(
            {
                "fi.skill.files_read.sha256": PATHS[0],
                ORDINAL_KEY: [1],
                "eval_attributes": QUOTED,
            }
        ),
        "attrs_string": {"fi.skill.files_read.name": PATHS[0], "kept": "value"},
        "metadata_json": QUOTED,
    }
    child = {
        **voice_span(CHILD, ROOT),
        "span_attributes": json.dumps(OLD_EVIDENCE),
        "metadata_json": QUOTED,
    }

    response = render_call(monkeypatch, [root, child], expected=None)

    assert response.status_code == 200
    result = response.data["result"]
    root_out, child_out = result["observation_span"]
    assert root_out["span_attributes"] == {
        **KEPT_ATTRIBUTES,
        "eval_attributes": KEPT_ATTRIBUTES,
    }
    assert root_out["metadata"] == KEPT_NONSPAN
    assert result["call_metadata"] == KEPT_NONSPAN
    assert child_out["span_attributes"] == KEPT_ATTRIBUTES
    assert child_out["metadata"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(result, default=str)


@pytest.mark.django_db
def test_read_trace_span_tool_does_not_return_file_evidence(project, monkeypatch):
    from ai_tools.base import ToolContext
    from ai_tools.registry import registry
    from tracer.models.trace import Trace

    span = _evidence_span()
    reader = MagicMock()
    reader.list_by_trace.return_value = [span]
    manager = MagicMock()
    manager.__enter__.return_value = reader
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: manager)
    monkeypatch.setattr(
        Trace.objects,
        "get",
        Mock(return_value=SimpleNamespace(project_id=project.id)),
    )
    context = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )

    result = registry.get("read_trace_span").run(
        {"trace_id": str(uuid.uuid4()), "span_id": span.id}, context
    )

    assert not result.is_error, result.content
    assert "### Metadata" in result.content and "### Events" in result.content
    assert "kept" in result.content
    assert "fi.skill.files_read" not in result.content
    assert PATHS[0] not in result.content


def test_replay_session_span_dict_does_not_carry_file_evidence():
    from tracer.utils.replay_session import _chspan_to_legacy_dict

    legacy = _chspan_to_legacy_dict(_evidence_span())

    assert legacy["span_attributes"] == KEPT_ATTRIBUTES
    assert legacy["eval_attributes"] == KEPT_ATTRIBUTES
    assert PATHS[0] not in json.dumps(legacy, default=str)
