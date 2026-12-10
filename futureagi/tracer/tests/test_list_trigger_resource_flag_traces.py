"""The trace lists and the voice list start the trace evidence read from a
resource-mark flag read with the page rows.

In an organization with no simulation run and no call, a span whose only
simulation mark sits in its resource attributes names nothing in its own
attributes or metadata. Each list content read therefore also returns one
boolean column per row (``has_resource_mark``), and the page's evidence read
starts when any row has it set.
"""

from types import SimpleNamespace

import pytest

from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.span_selectors import merge_content_rows
from tracer.services.simulation_recordings import recording_resource_path_sql
from tracer.views import trace as trace_view

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
ROOT_IDENTITY = (
    PROJECT_ID,
    "trace-1",
    "root-1",
    1_785_369_600_123_456,
    "conversation",
    "svc",
    1_785_369_600_000_000,
    2,
)
TRACE_KEY = (PROJECT_ID, "trace-1")


def _select_list(query: str) -> str:
    """The outermost select list of a content query."""
    return query.split("FROM (", 1)[0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_cls", [TraceListQueryBuilderV2, VoiceCallListQueryBuilderV2]
)
def test_content_read_returns_the_resource_mark_flag_last(builder_cls):
    query, _ = builder_cls(project_id=PROJECT_ID).build_content_query(
        ["trace-1"], root_identities=[ROOT_IDENTITY]
    )

    # One flag column, from the shared resource-path test, over every stored
    # version of the root, taken at the end of the select list.
    assert f"max({recording_resource_path_sql()}) AS _root_resource_mark" in query
    assert _select_list(query).rstrip().endswith(
        "_root_resource_mark AS has_resource_mark"
    )
    # The resource attributes themselves are never selected.
    assert "toJSONString(resource_attrs)" not in query
    assert "AS resource_attrs" not in query


@pytest.mark.unit
def test_merge_content_rows_defaults_the_flag_to_unset():
    rows = [{"project_id": PROJECT_ID, "trace_id": "a"}]
    merge_content_rows(
        rows,
        [{"project_id": PROJECT_ID, "trace_id": "b", "has_resource_mark": 1}],
        id_key=("project_id", "trace_id"),
        keys=("input", "has_resource_mark"),
    )
    assert rows[0]["has_resource_mark"] == 0

    rows = [{"project_id": PROJECT_ID, "trace_id": "b"}]
    merge_content_rows(
        rows,
        [{"project_id": PROJECT_ID, "trace_id": "b", "has_resource_mark": 1}],
        id_key=("project_id", "trace_id"),
        keys=("input", "has_resource_mark"),
    )
    assert rows[0]["has_resource_mark"] == 1


class _FakeGate:
    """Stands in for the page gate; records the evidence it was handed."""

    instances: list = []

    def __init__(self, organization, span_attributes, trace_keys, **kwargs):
        self.evidence = kwargs.get("evidence")
        type(self).instances.append(self)

    def withholds_trace(self, trace_key):
        return False


@pytest.fixture
def gate_env(monkeypatch):
    """An organization with no simulation run and no call, and a recorder for
    the evidence read."""
    from simulate.utils import recording_visibility

    reads: list = []
    _FakeGate.instances = []
    sentinel = object()

    def fake_read(keys, **kwargs):
        reads.append(list(keys))
        return sentinel

    monkeypatch.setattr(simulation_recordings, "read_trace_evidence", fake_read)
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda request: object()
    )
    monkeypatch.setattr(simulation_recordings, "request_recording_memo", lambda r: {})
    monkeypatch.setattr(
        recording_visibility,
        "organization_has_calls",
        lambda organization, memo=None: False,
    )
    monkeypatch.setattr(trace_view, "TracePageRecordingGate", _FakeGate)
    return SimpleNamespace(reads=reads, sentinel=sentinel)


def _gate(resource_marks, **kwargs):
    return trace_view._trace_row_gate(
        object(),
        [{"plain": "value"}],
        [{}],
        [TRACE_KEY],
        read_deadline=object(),
        resource_marks=resource_marks,
        **kwargs,
    )


@pytest.mark.unit
def test_set_flag_starts_the_evidence_read_with_no_run_and_no_call(gate_env):
    _gate([1])

    assert gate_env.reads == [[TRACE_KEY]]
    assert _FakeGate.instances[-1].evidence is gate_env.sentinel


@pytest.mark.unit
@pytest.mark.parametrize("flag", [0, None, False, "", "0"])
def test_unset_flag_does_not_start_the_evidence_read(gate_env, flag):
    gate = _gate([flag])

    assert gate_env.reads == []
    assert _FakeGate.instances[-1].evidence is None
    assert gate.withholds_trace(TRACE_KEY) is False


@pytest.mark.unit
def test_no_flags_given_does_not_start_the_evidence_read(gate_env):
    _gate(None)

    assert gate_env.reads == []


@pytest.mark.unit
def test_any_row_with_the_flag_starts_the_read_for_the_page(gate_env):
    trace_view._trace_row_gate(
        object(),
        [{"a": 1}, {"b": 2}],
        [{}, {}],
        [TRACE_KEY, (PROJECT_ID, "trace-2")],
        read_deadline=object(),
        resource_marks=[0, 1],
    )

    assert gate_env.reads == [[TRACE_KEY, (PROJECT_ID, "trace-2")]]
