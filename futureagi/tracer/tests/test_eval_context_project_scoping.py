"""Tenant scoping for optional eval data-injection context reads."""

from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
)
from tracer.utils.eval import build_session_context, build_trace_context


class _ContextReader:
    def __init__(self, *, fail_session_discovery=False, refusal=None):
        self.fail_session_discovery = fail_session_discovery
        # Raised by the span reads, as a reader that rebuilds span content
        # raises when the content cannot be read.
        self.refusal = refusal
        self.trace_call = None
        self.session_discovery_call = None
        self.session_span_call = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def list_by_trace(self, trace_id, *, project_id=None):
        self.trace_call = (trace_id, project_id)
        if self.refusal is not None:
            raise self.refusal
        return []

    def session_trace_ids(self, project_id, session_id):
        self.session_discovery_call = (project_id, session_id)
        if self.fail_session_discovery:
            raise TimeoutError("optional session context unavailable")
        return ["trace-1"]

    def list_by_session(self, session_id, *, project_id=None):
        self.session_span_call = (session_id, project_id)
        if self.refusal is not None:
            raise self.refusal
        return []


class _EmptyTraceQuery:
    def order_by(self, *_args):
        return self

    def __getitem__(self, _key):
        return []

    def count(self):
        return 0


def test_trace_context_scopes_span_read_to_trace_project(monkeypatch):
    reader = _ContextReader()
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)

    context = build_trace_context(
        SimpleNamespace(id="trace-1", project_id="project-1", created_at=None)
    )

    assert reader.trace_call == ("trace-1", "project-1")
    assert context["id"] == "trace-1"
    assert context["spans"] == []


def test_session_context_scopes_ch_and_pg_reads_to_session_project(monkeypatch):
    from tracer.models.trace import Trace

    reader = _ContextReader()
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    pg_calls = []

    def _filter(**kwargs):
        pg_calls.append(kwargs)
        return _EmptyTraceQuery()

    monkeypatch.setattr(Trace.objects, "filter", _filter)
    session = SimpleNamespace(
        id="session-1",
        project_id="project-1",
        name="session",
        bookmarked=False,
        created_at=None,
    )

    context = build_session_context(session)

    assert context is not None
    assert reader.session_discovery_call == ("project-1", "session-1")
    assert reader.session_span_call == ("session-1", "project-1")
    assert pg_calls == [
        {
            "project_id": "project-1",
            "id__in": ["trace-1"],
            "deleted": False,
        }
    ]


def test_session_context_keeps_optional_failure_semantics(monkeypatch):
    reader = _ContextReader(fail_session_discovery=True)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    session = SimpleNamespace(
        id="session-1",
        project_id="project-1",
        name="session",
        bookmarked=False,
        created_at=None,
    )

    assert build_session_context(session) is None


_REFUSALS = [
    TrajectoryHydrationUnavailable("items_not_yet_visible"),
    TrajectoryHydrationUnavailable("kill_switch"),
    TrajectoryContentUnavailable(surface="span_reader"),
]


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_trace_context_raises_a_refused_span_read_instead_of_an_empty_one(
    monkeypatch, refusal
):
    """An empty trace context reads as a trace with no spans, and the evaluator
    would judge it; the refusal reaches the caller instead."""
    reader = _ContextReader(refusal=refusal)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)

    with pytest.raises(type(refusal)) as captured:
        build_trace_context(
            SimpleNamespace(id="trace-1", project_id="project-1", created_at=None)
        )

    assert captured.value is refusal
    assert reader.trace_call == ("trace-1", "project-1")


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_session_context_raises_a_refused_span_read_instead_of_none(
    monkeypatch, refusal
):
    from tracer.models.trace import Trace

    reader = _ContextReader(refusal=refusal)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    monkeypatch.setattr(Trace.objects, "filter", lambda **_kwargs: _EmptyTraceQuery())
    session = SimpleNamespace(
        id="session-1",
        project_id="project-1",
        name="session",
        bookmarked=False,
        created_at=None,
    )

    with pytest.raises(type(refusal)) as captured:
        build_session_context(session)

    assert captured.value is refusal
    assert reader.session_span_call == ("session-1", "project-1")
def test_trace_context_marks_failed_tool_evidence_unavailable(monkeypatch):
    from tracer.services.clickhouse.v2 import span_reader
    from tracer.services.clickhouse.query_builders import trace_usage

    span = SimpleNamespace(
        id="span-1",
        name="tool",
        observation_type="tool",
        status="ERROR",
        parent_span_id=None,
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        attributes_extra={},
        total_tokens=0,
        latency_ms=0,
    )

    reader = _ContextReader()
    reader.list_by_trace = lambda trace_id, project_id=None: [span]

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    monkeypatch.setattr(
        trace_usage, "repeated_usage_summary_ids", lambda _spans: set()
    )

    def _raise_on_merge(*_args, **_kwargs):
        raise ValueError("malformed span attributes")

    monkeypatch.setattr(span_reader, "merge_span_attributes", _raise_on_merge)

    context = build_trace_context(
        SimpleNamespace(id="trace-1", project_id="project-1", created_at=None)
    )

    assert context["span_evidence_available"] is False
    assert context["spans"][0]["tool_call_evidence"] == {}
