"""The request-path readers that show span content carry the
``content_unavailable`` marker (fakes, no live ClickHouse or Postgres).

Each surface is driven on an items_v1 row whose items are present (the full
rebuilt content is shown, with no marker), on the same row with its items
missing (the stored preview is shown and marked), and on an inline row
(unchanged, no marker):

- the trace-detail header synthesized from the root span;
- the voice-call detail builder (root and child spans);
- the public shared-trace header;
- the annotation source mapper, its grid previews and the persisted preview.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.services.clickhouse.v2 import span_reader, trajectory_hydration
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_UNAVAILABLE_KEY,
    ENCODING_ITEMS_V1,
    SENTINEL_PROMOTED_INPUT_KEY,
    hydrate_chspans,
    hydrate_span_dicts,
)
from tracer.tests.trajectory_envelope_fixtures import envelope as _envelope
from tracer.tests.trajectory_envelope_fixtures import side as _side
from tracer.tests.trajectory_read_state_support import install_default_schema_probe

PROJECT_ID = "P1"
SESSION_ID = "22222222-2222-4222-8222-222222222222"
TRACE_ID = "33333333-3333-4333-8333-333333333333"
FULL_MESSAGE = '{"role":"user","content":"the full rebuilt question"}'
SHAPE, FULL_INPUT = _side(["[", "]"], "m", [FULL_MESSAGE])
ITEM_HASH = ("f" * 8 + "0" * 24)[:32]
PREVIEW = "preview..."
NOW = datetime(2026, 11, 20, 12, 15, tzinfo=UTC)

# (name, items_v1, items present)
CASES = [
    ("hydrated", True, True),
    ("missing", True, False),
    ("inline", False, True),
]


@pytest.fixture(autouse=True)
def _read_ready(monkeypatch, settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = True
    install_default_schema_probe(monkeypatch)
    yield
    trajectory_hydration.reset_read_state_cache()


def _pointer_fields(items_v1: bool) -> dict:
    if not items_v1:
        return {
            "input": FULL_INPUT,
            "input_item_hashes": [],
            "output_item_hashes": [],
            "tool_def_hashes": [],
            "item_scope_id": "",
            "payload_encoding": "inline",
            "payload_envelope": "",
        }
    return {
        "input": PREVIEW,
        "input_item_hashes": [ITEM_HASH],
        "output_item_hashes": [],
        "tool_def_hashes": [],
        "item_scope_id": SESSION_ID,
        "payload_encoding": ENCODING_ITEMS_V1,
        "payload_envelope": _envelope(**{"in": SHAPE}),
    }


def _item_dicts(present: bool) -> list[dict]:
    if not present:
        return []
    return [{"scope_id": SESSION_ID, "item_hash": ITEM_HASH, "content": FULL_MESSAGE}]


def _expect(name: str, value) -> None:
    """The side as each case must show it."""
    if name == "missing":
        assert value == PREVIEW
    elif isinstance(value, str):
        assert value == FULL_INPUT
    else:
        assert value == json.loads(FULL_INPUT)


def _expect_marker(name: str, obj: dict) -> None:
    if name == "missing":
        assert obj[CONTENT_UNAVAILABLE_KEY] == ["input"]
    else:
        assert CONTENT_UNAVAILABLE_KEY not in obj


# --------------------------------------------------------------------------- #
# Trace detail: the synthesized trace header
# --------------------------------------------------------------------------- #
def _detail_row(items_v1: bool, **overrides) -> dict:
    row = {
        "project_id": PROJECT_ID,
        "trace_id": TRACE_ID,
        "id": "span-1",
        "observation_type": "llm",
        "service_name": "agent",
        "start_time": NOW,
        "start_hour": NOW.replace(minute=0),
        "_version": "7",
        "is_deleted": 0,
        "parent_span_id": "",
        "name": "llm.call",
        "end_time": NOW + timedelta(seconds=1),
        "output": "done",
        "model": "gpt-4o",
        "latency_ms": 1000,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.001,
        "status": "OK",
        "status_message": "",
        "tags": "[]",
        "span_events": "[]",
        "provider": "openai",
        "span_attributes": json.dumps(
            {SENTINEL_PROMOTED_INPUT_KEY: "input.value"}
            if items_v1
            else {"input.value": FULL_INPUT}
        ),
        "project_version_id": None,
        "custom_eval_config_id": None,
        "trace_session_id": SESSION_ID,
        "metadata_json": "{}",
        "resource_attrs": "{}",
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
        **_pointer_fields(items_v1),
    }
    row.update(overrides)
    return row


class _DetailAnalytics:
    """Answers the trace-detail statements for the given span rows."""

    def __init__(self, rows: list[dict], items: list[dict]):
        self.rows = rows
        self.items = items
        self.queries: list[str] = []

    def execute_ch_query(self, query, params=None, **_kwargs):
        self.queries.append(query)
        if "FROM trajectory_items" in query:
            return SimpleNamespace(data=list(self.items), complete=True)
        if "latest_physical_spans" in query:
            return SimpleNamespace(data=[dict(r) for r in self.rows], complete=True)
        if "AS latest_version" in query:
            # The identity statement (the annotation statement has no version).
            return SimpleNamespace(
                data=[
                    {
                        "project_id": PROJECT_ID,
                        "trace_id": TRACE_ID,
                        "span_id": r["id"],
                        "start_time": r["start_time"],
                        "latest_is_deleted": 0,
                        "latest_version": 7,
                    }
                    for r in self.rows
                ],
                complete=True,
            )
        return SimpleNamespace(data=[], complete=True)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "items_v1", "present"), CASES)
def test_trace_detail_header_carries_root_content_unavailable(name, items_v1, present):
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        retrieve_trace_detail_ch,
    )
    from tracer.tests.test_ch25_trace_detail_v2 import _patch_v2_pg

    analytics = _DetailAnalytics([_detail_row(items_v1)], _item_dicts(present))
    with ExitStack() as stack:
        _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
        result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), TRACE_ID, analytics)

    root = result["observation_spans"][0]["observation_span"]
    header = result["trace"]
    _expect(name, root["input"])
    _expect(name, header["input"])
    _expect_marker(name, root)
    _expect_marker(name, header)
    assert any("FROM trajectory_items" in q for q in analytics.queries) is (items_v1)


# --------------------------------------------------------------------------- #
# Voice call detail: root and child spans
# --------------------------------------------------------------------------- #
ROOT_ID, CHILD_ID = "0123456789abcdef", "abcdef0123456789"


def _voice_rows(items_v1: bool, present: bool) -> list[dict]:
    rows = [
        {
            "id": ROOT_ID,
            "project_id": PROJECT_ID,
            "trace_id": TRACE_ID,
            "parent_span_id": None,
            "observation_type": "conversation",
            "start_time": NOW,
            "output": "call ended",
            "span_attributes": "{}",
            **_pointer_fields(items_v1),
        },
        {
            "id": CHILD_ID,
            "project_id": PROJECT_ID,
            "trace_id": TRACE_ID,
            "parent_span_id": ROOT_ID,
            "observation_type": "llm",
            "start_time": NOW + timedelta(seconds=1),
            "output": "llm answer",
            "span_attributes": "{}",
            **_pointer_fields(items_v1),
        },
    ]
    # The same hydration read_trace_detail runs on its content rows.
    return hydrate_span_dicts(rows, lambda _sql, _params: _item_dicts(present))


def _render_voice(monkeypatch, rows):
    from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
    from tracer.views.trace import TraceView

    monkeypatch.setattr(
        "tracer.views.trace._simulation_context_for_voice_call", lambda **_: {}
    )
    # The detail reads the request organization; the simulation context
    # it is passed to is stubbed above.
    request = SimpleNamespace(organization=SimpleNamespace(id=None), user=None)
    detail = TraceDetailRead(PROJECT_ID, tuple(rows), (), (), (), 2, 1.0)
    return TraceView()._voice_call_detail_clickhouse(request, TRACE_ID, detail, [])


@pytest.mark.unit
@pytest.mark.parametrize(("name", "items_v1", "present"), CASES)
def test_voice_call_detail_carries_content_unavailable(
    monkeypatch, name, items_v1, present
):
    from tracer.serializers.trace import TraceVoiceCallDetailResponseSerializer

    response = _render_voice(monkeypatch, _voice_rows(items_v1, present))
    assert response.status_code == 200, response.data
    # The endpoint validates its response strictly: the marker must pass.
    TraceVoiceCallDetailResponseSerializer(data=response.data).is_valid(
        raise_exception=True
    )
    root, child = response.data["result"]["observation_span"]
    assert (root["id"], child["id"]) == (ROOT_ID, CHILD_ID)
    _expect(name, child["input"])
    _expect_marker(name, child)
    _expect_marker(name, root)


# --------------------------------------------------------------------------- #
# CHSpan readers: shared-trace header and annotation sources
# --------------------------------------------------------------------------- #
def _chspan(items_v1: bool, present: bool, **overrides):
    pointers = _pointer_fields(items_v1)
    span = span_reader.CHSpan(
        **{
            **dict.fromkeys(span_reader._DATA_KEYS, ""),
            "id": "span-1",
            "project_id": PROJECT_ID,
            "trace_id": TRACE_ID,
            "parent_span_id": "",
            "name": "llm.call",
            "observation_type": "llm",
            "start_time": NOW,
            "end_time": NOW,
            "latency_ms": 10,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cost": None,
            "org_id": None,
            "project_version_id": None,
            "end_user_id": None,
            "trace_session_id": SESSION_ID,
            "prompt_version_id": None,
            "prompt_label_id": None,
            "custom_eval_config_id": None,
            "attrs_string": {},
            "attrs_number": {},
            "attrs_bool": {},
            "streaming": None,
            "temperature": None,
            "top_p": None,
            "max_tokens": None,
            "is_deleted": 0,
            # Written long ago: a missing item is lost, not replica lag.
            "created_at": NOW - timedelta(days=1),
            "output": "done",
            "tags": "[]",
            "span_events": "[]",
            "metadata": "{}",
            "resource_attrs": "{}",
            "attributes_extra": json.dumps(
                {SENTINEL_PROMOTED_INPUT_KEY: "input.value"} if items_v1 else {}
            ),
            "input": pointers["input"],
            "input_item_hashes": tuple(pointers["input_item_hashes"]),
            "item_scope_id": pointers["item_scope_id"],
            "payload_encoding": pointers["payload_encoding"],
            "payload_envelope": pointers["payload_envelope"],
        }
    )
    span = replace(span, **overrides) if overrides else span
    items = [
        (item["scope_id"], item["item_hash"], item["content"])
        for item in _item_dicts(present)
    ]
    (hydrated,) = hydrate_chspans([span], lambda _sql, _params: items)
    return hydrated


@pytest.mark.unit
@pytest.mark.parametrize(("name", "items_v1", "present"), CASES)
def test_shared_trace_header_carries_root_content_unavailable(name, items_v1, present):
    from tracer.models.trace import Trace
    from tracer.views.shared_link import _shared_trace_header

    root = span_reader.CHSpanReader.to_django_dict(_chspan(items_v1, present))
    manager = MagicMock()
    manager.filter.return_value.first.return_value = None
    with patch.object(Trace, "no_workspace_objects", manager):
        header = _shared_trace_header(
            TRACE_ID, PROJECT_ID, [{"observation_span": root, "children": []}]
        )
    _expect(name, header["input"])
    _expect_marker(name, root)
    _expect_marker(name, header)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "items_v1", "present"), CASES)
def test_annotation_source_dict_and_previews_carry_content_unavailable(
    name, items_v1, present
):
    from model_hub.utils import annotation_queue_helpers as helpers

    span = _chspan(items_v1, present)
    content = span_reader.chspan_to_annotation_source_dict(span)
    _expect(name, content["input"])
    _expect_marker(name, content)
    if name == "hydrated":
        # The promoted attribute is rebuilt from the full content.
        assert "input.value" in content["span_attributes"]
    if name == "missing":
        # ... and never from the preview.
        assert "input.value" not in content["span_attributes"]

    span_preview = helpers._span_preview_payload(span)
    trace_preview = helpers._trace_preview_payload(span)
    _expect_marker(name, span_preview)
    _expect_marker(name, trace_preview)
    if name == "missing":
        assert span_preview["input_preview"] == PREVIEW
    else:
        assert span_preview["input_preview"] == helpers._truncate(FULL_INPUT, 200)

    # A preview of content that could not be read is never persisted.
    persisted = helpers.preview_payload_for_source(
        helpers.QueueItemSourceType.OBSERVATION_SPAN.value, span
    )
    persisted_trace = helpers.preview_payload_for_source(
        helpers.QueueItemSourceType.TRACE.value, SimpleNamespace(root_span=span)
    )
    if name == "missing":
        assert persisted is None and persisted_trace is None
    else:
        assert persisted == span_preview and persisted_trace == trace_preview


class _Cache:
    def __init__(self, span):
        self._span = span

    def span(self, _span_id):
        return self._span

    def trace_root(self, _trace_id):
        return self._span


def _served_as_it_is_gate():
    """A recording gate that serves every source as it is. These spans link
    no simulation call and the items name no organization, so the real gate
    has no recording evidence to read here; the recording rules have their
    own tests (model_hub/tests/test_annotation_queue_recording_gate.py)."""
    from model_hub.utils.annotation_queue_helpers import SourceRecordingGate

    class _ServedAsItIs(SourceRecordingGate):
        def serve(self, item, content):
            return content

    return _ServedAsItIs()


@pytest.mark.unit
@pytest.mark.parametrize(("name", "items_v1", "present"), CASES)
def test_resolve_source_content_and_preview_carry_content_unavailable(
    name, items_v1, present
):
    from model_hub.utils import annotation_queue_helpers as helpers

    span = _chspan(items_v1, present)
    cache = _Cache(span)
    span_item = SimpleNamespace(
        id="item-1",
        source_type=helpers.QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span.id,
        project_id=None,
    )
    trace_item = SimpleNamespace(
        id="item-2",
        source_type=helpers.QueueItemSourceType.TRACE.value,
        trace_id=TRACE_ID,
        project_id=None,
    )
    for item, kind in ((span_item, "observation_span"), (trace_item, "trace")):
        content = helpers.resolve_source_content(
            item, ch_cache=cache, recording_gate=_served_as_it_is_gate()
        )
        assert content["type"] == kind
        _expect(name, content["input"])
        _expect_marker(name, content)
        preview = helpers.resolve_source_preview(item, ch_cache=cache)
        assert preview["type"] == kind
        _expect_marker(name, preview)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "items_v1", "present"), CASES)
def test_annotation_export_marks_unavailable_sides(name, items_v1, present):
    from model_hub.views.annotation_queues import (
        _content_unavailable_sides,
        _mark_unavailable_export_content,
    )

    content = span_reader.chspan_to_annotation_source_dict(_chspan(items_v1, present))
    exported = _mark_unavailable_export_content(content)
    if name == "missing":
        assert _content_unavailable_sides(content) == ["input"]
        assert exported["input"] == (
            trajectory_hydration.CSV_UNAVAILABLE_PREFIX + PREVIEW
        )
        assert exported[CONTENT_UNAVAILABLE_KEY] == ["input"]
        # The resolved content itself is left unchanged.
        assert content["input"] == PREVIEW
    else:
        assert _content_unavailable_sides(content) == []
        assert exported is content
        _expect(name, exported["input"])


@pytest.mark.unit
def test_filter_add_never_persists_a_preview_of_unavailable_content(monkeypatch):
    from model_hub.utils import annotation_queue_helpers as helpers

    roots = {
        f"trace-{name}": _chspan(items_v1, present, trace_id=f"trace-{name}")
        for name, items_v1, present in CASES
    }
    monkeypatch.setattr(
        helpers, "_batch_ch_trace_roots", lambda trace_ids, **_kwargs: roots
    )
    _available, _count, _message, previews = (
        helpers.filter_available_source_ids_for_annotation(
            helpers.QueueItemSourceType.TRACE.value,
            list(roots),
            project_id=PROJECT_ID,
        )
    )
    # The missing root's item keeps a NULL preview: the live read marks it.
    assert set(previews) == {"trace-hydrated", "trace-inline"}
    for trace_id in previews:
        assert CONTENT_UNAVAILABLE_KEY not in previews[trace_id]
        assert previews[trace_id]["input_preview"] == FULL_INPUT
