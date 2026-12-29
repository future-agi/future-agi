"""Live ClickHouse 25.3 proof that the request-path readers carry the
``content_unavailable`` marker.

The traces of ``test_trajectory_surfaces_ch25`` are written to a private
database twice: COMPACT (every conversation side items_v1, the preview in
``input`` holding none of the content) and INLINE (the same span ids as dev
rows). The activity root of T4 is written as a voice ``conversation`` so the
voice-call detail has a root with compacted children.

Every surface is read for COMPACT with the store READY and for INLINE with
it NOT_READY and must show the same full content with no marker; under the
kill switch (KILLED) the COMPACT read shows the stored preview and marks it:

- the trace-detail header synthesized from the root span;
- the voice-call detail builder;
- the public shared-trace resource (header and spans);
- the annotation source mapper, content resolver and JSON export marking.
"""

from __future__ import annotations

import contextlib
import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import Q

from conftest import _ch_test_apply_v2_schema
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_UNAVAILABLE_KEY,
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.tests.test_trajectory_surfaces_ch25 import (
    COMPACT,
    CONV1,
    CONV_ERR,
    CONV_MEDIA,
    CONV_PLAIN,
    INLINE,
    PREVIEW,
    T1,
    T4,
    _insert,
    _open,
    _rows,
    _span_id,
)

pytestmark = pytest.mark.integration

READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY
KILLED = TrajectoryReadState.KILLED
EACH = ((COMPACT, READY), (INLINE, NOT_READY))


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


class _NativeAnalytics:
    """The analytics executor shape the trace-detail reads use."""

    def __init__(self, native):
        self.native = native

    def execute_ch_query(
        self, query, params=None, *, timeout_ms=None, settings=None, **_kwargs
    ):
        rows, columns = self.native.execute(
            query, params or None, settings=dict(settings or {}), with_column_types=True
        )
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows], complete=True
        )


@pytest.fixture(scope="module")
def chdb():
    stack, database, http, native = _open("test_traj_ui_", _ch_test_apply_v2_schema)
    with stack:
        for project in (COMPACT, INLINE):
            spans, items = _rows(project)
            for row in spans:
                if row["id"] == _span_id("r4"):
                    row["observation_type"] = "conversation"
            if items:
                _insert(http, "trajectory_items", items)
            _insert(http, "spans", spans)
        yield SimpleNamespace(
            database=database,
            http=http,
            native=native,
            analytics=_NativeAnalytics(native),
        )


def _reader(chdb):
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = chdb.http
    return reader


# --------------------------------------------------------------------------- #
# Trace detail: the synthesized trace header
# --------------------------------------------------------------------------- #
def _patch_pg(stack, project):
    """The Postgres surfaces trace detail touches: the project is readable,
    there is no PG Trace row and no eval config."""
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    projects = MagicMock()
    scope = projects.filter.return_value
    scope.filter.return_value = scope
    scope.values_list.return_value.__getitem__.return_value = [project]
    stack.enter_context(patch.object(Project, "no_workspace_objects", projects))
    traces = MagicMock()
    traces.filter.return_value.first.return_value = None
    stack.enter_context(patch.object(Trace, "objects", traces))
    configs = MagicMock()
    selected = configs.filter.return_value.select_related.return_value
    selected.__getitem__.return_value = []
    stack.enter_context(patch.object(CustomEvalConfig, "objects", configs))
    stack.enter_context(
        patch(
            "tracer.views.trace._project_workspace_scope_q",
            lambda request, project_prefix="": Q(),
        )
    )


def _trace_detail(chdb, monkeypatch, project, state):
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        retrieve_trace_detail_ch,
    )

    real = trace_detail_reads.read_trace_detail
    # Annotations are a separate (Postgres-replicated) table this database
    # does not carry; they never touch span content.
    monkeypatch.setattr(
        trace_detail_reads,
        "read_trace_detail",
        lambda **kwargs: real(**{**kwargs, "include_annotations": False}),
    )
    with ExitStack() as stack, pinned_read_state(state):
        _patch_pg(stack, project)
        return retrieve_trace_detail_ch(
            MagicMock(), MagicMock(), T1, chdb.analytics, project_id=project
        )


def test_trace_detail_header_hydrated_and_marked_under_kill_switch(chdb, monkeypatch):
    seen = {}
    for project, state in EACH:
        result = _trace_detail(chdb, monkeypatch, project, state)
        header = result["trace"]
        root = result["observation_spans"][0]["observation_span"]
        assert CONTENT_UNAVAILABLE_KEY not in header
        assert CONTENT_UNAVAILABLE_KEY not in root
        seen[project] = (header["input"], root["input"])
    assert seen[COMPACT] == seen[INLINE]
    assert seen[COMPACT][0] == json.loads(CONV1[0])

    killed = _trace_detail(chdb, monkeypatch, COMPACT, KILLED)
    header = killed["trace"]
    root = killed["observation_spans"][0]["observation_span"]
    assert header["input"] == PREVIEW
    assert header[CONTENT_UNAVAILABLE_KEY] == ["input"]
    assert root[CONTENT_UNAVAILABLE_KEY] == ["input"]


# --------------------------------------------------------------------------- #
# Voice call detail
# --------------------------------------------------------------------------- #
def _voice_detail(chdb, monkeypatch, project, state):
    from tracer.serializers.trace import TraceVoiceCallDetailResponseSerializer
    from tracer.services.clickhouse.v2.trace_detail_reads import read_trace_detail
    from tracer.views.trace import TraceView

    monkeypatch.setattr(
        "tracer.views.trace._simulation_context_for_voice_call", lambda **_: {}
    )
    # The recording gate reads the trace's Postgres trace row; there is none.
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.trace_row_metadata", lambda *_: None
    )
    with pinned_read_state(state):
        detail = read_trace_detail(
            analytics=chdb.analytics,
            project_ids=[project],
            trace_id=T4,
            eval_config_ids_resolver=lambda _project_id: [],
            include_annotations=False,
            deadline_ms=6000,
        )
    # The detail reads the request organization; the simulation context
    # it is passed to is stubbed above.
    request = SimpleNamespace(organization=SimpleNamespace(id=None), user=None)
    response = TraceView()._voice_call_detail_clickhouse(request, T4, detail, [])
    assert response.status_code == 200, response.data
    TraceVoiceCallDetailResponseSerializer(data=response.data).is_valid(
        raise_exception=True
    )
    return {
        span["id"]: (span.get("input"), span.get(CONTENT_UNAVAILABLE_KEY))
        for span in response.data["result"]["observation_span"]
    }


def test_voice_call_detail_hydrated_and_marked_under_kill_switch(chdb, monkeypatch):
    compacted = {_span_id(name) for name in ("a2", "a3", "a4")}
    seen = {}
    for project, state in EACH:
        spans = _voice_detail(chdb, monkeypatch, project, state)
        assert all(marker is None for _input, marker in spans.values()), spans
        seen[project] = spans
    assert seen[COMPACT] == seen[INLINE]
    compact = seen[COMPACT]
    assert compact[_span_id("a2")][0] == CONV_MEDIA[0]
    assert compact[_span_id("a3")][0] == CONV_PLAIN[0]
    assert compact[_span_id("a4")][0] == CONV_ERR[0]

    killed = _voice_detail(chdb, monkeypatch, COMPACT, KILLED)
    assert set(killed) == set(compact)
    for span_id, (value, marker) in killed.items():
        if span_id in compacted:
            assert (value, marker) == (PREVIEW, ["input"]), span_id
        else:
            # The conversation root and the tool call are inline rows.
            assert marker is None, span_id
            assert value == compact[span_id][0], span_id


# --------------------------------------------------------------------------- #
# Shared trace resource
# --------------------------------------------------------------------------- #
def _shared_trace(chdb, monkeypatch, project, state):
    from tracer.models.trace import Trace
    from tracer.views import shared_link

    reader = _reader(chdb)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        lambda: contextlib.nullcontext(reader),
    )
    monkeypatch.setattr(
        shared_link, "_get_shared_trace_project_id", lambda *_args: project
    )
    monkeypatch.setattr(
        "tracer.utils.shared_trace_projection._policy_mode", lambda _pid: None
    )
    traces = MagicMock()
    traces.filter.return_value.first.return_value = None
    link = SimpleNamespace(
        id="link-1",
        resource_type="trace",
        resource_id=T1,
        organization=None,
        workspace=None,
    )
    with (
        patch.object(Trace, "no_workspace_objects", traces),
        pinned_read_state(state),
    ):
        resolved = shared_link._resolve_resource(link)
    assert resolved is not None
    return resolved["trace"], resolved["observation_spans"][0]["observation_span"]


def test_shared_trace_header_hydrated_and_marked_under_kill_switch(chdb, monkeypatch):
    seen = {}
    for project, state in EACH:
        header, root = _shared_trace(chdb, monkeypatch, project, state)
        assert CONTENT_UNAVAILABLE_KEY not in header
        assert CONTENT_UNAVAILABLE_KEY not in root
        seen[project] = (header["input"], root["input"])
    assert seen[COMPACT] == seen[INLINE]
    assert seen[COMPACT][0] == json.loads(CONV1[0])

    header, root = _shared_trace(chdb, monkeypatch, COMPACT, KILLED)
    assert header["input"] == PREVIEW
    assert header[CONTENT_UNAVAILABLE_KEY] == ["input"]
    assert root[CONTENT_UNAVAILABLE_KEY] == ["input"]


# --------------------------------------------------------------------------- #
# Annotation sources and exports
# --------------------------------------------------------------------------- #
class _Cache:
    def __init__(self, span):
        self._span = span

    def span(self, _span_id):
        return self._span

    def trace_root(self, _trace_id):
        return self._span


def _served_as_it_is_gate():
    """A recording gate that serves every source as it is. This span links
    no simulation call and the item names no organization, so the real gate
    has no recording evidence to read here; the recording rules have their
    own tests (model_hub/tests/test_annotation_queue_recording_gate.py)."""
    from model_hub.utils.annotation_queue_helpers import SourceRecordingGate

    class _ServedAsItIs(SourceRecordingGate):
        def serve(self, item, content):
            return content

    return _ServedAsItIs()


def _annotation_content(chdb, project, state):
    from model_hub.utils import annotation_queue_helpers as helpers

    with pinned_read_state(state):
        span = _reader(chdb).get(_span_id("r1"), project_id=project)
    assert span is not None
    item = SimpleNamespace(
        id="item-1",
        source_type=helpers.QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span.id,
        project_id=None,
    )
    cache = _Cache(span)
    return (
        helpers.resolve_source_content(
            item, ch_cache=cache, recording_gate=_served_as_it_is_gate()
        ),
        helpers.resolve_source_preview(item, ch_cache=cache),
    )


def test_annotation_source_hydrated_and_marked_under_kill_switch(chdb):
    from model_hub.views.annotation_queues import _mark_unavailable_export_content

    seen = {}
    for project, state in EACH:
        content, preview = _annotation_content(chdb, project, state)
        assert CONTENT_UNAVAILABLE_KEY not in content
        assert CONTENT_UNAVAILABLE_KEY not in preview
        assert _mark_unavailable_export_content(content) is content
        seen[project] = (content["input"], preview["input_preview"])
    assert seen[COMPACT] == seen[INLINE]
    assert seen[COMPACT][0] == json.loads(CONV1[0])

    content, preview = _annotation_content(chdb, COMPACT, KILLED)
    assert content["input"] == PREVIEW
    assert content[CONTENT_UNAVAILABLE_KEY] == ["input"]
    assert preview[CONTENT_UNAVAILABLE_KEY] == ["input"]
    exported = _mark_unavailable_export_content(content)
    assert exported["input"] == trajectory_hydration.CSV_UNAVAILABLE_PREFIX + PREVIEW
