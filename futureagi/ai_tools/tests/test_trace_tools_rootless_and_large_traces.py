"""The trace tools open a trace with no stored root, and read only what they show.

A trace's root can be missing from the span store: it is written when it ends,
and a service called by one that is not traced never has it. Such a trace opens
on the trace page, so the tools open it too. A large trace is read one span at
a time, or its first spans only. The span store is a stub.
"""

import uuid
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_project
from ai_tools.tools.tracing.explore_trace import ExploreTraceTool
from tracer.models.trace_error_analysis import TraceErrorAnalysis
from tracer.tests._falcon_analysis import finding_params, score_params
from tracer.tests.test_simulation_call_recordings import SPAN_START, ch_span

pytestmark = pytest.mark.django_db


class _Store:
    """The span reads of the tools over ``spans``, in start-time order. The
    newest copy of a trace is the one listed last."""

    def __init__(self, spans):
        self.spans = spans
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def _held(self, trace_id, project_ids):
        return [
            span
            for span in self.spans
            if span.trace_id == trace_id and span.project_id in project_ids
        ]

    def root_ids_by_trace_ids(self, trace_ids, project_ids):
        (trace_id,) = trace_ids
        for span in self._held(trace_id, project_ids):
            if not span.parent_span_id:
                return {trace_id: (span.id, span.project_id)}
        return {}

    def newest_trace_project(self, trace_id, project_ids):
        held = self._held(trace_id, project_ids)
        return held[-1].project_id if held else None

    def get(self, span_id, *, project_id, trace_id):
        self.calls.append(("get", span_id))
        held = self._held(trace_id, [project_id])
        return next((span for span in held if span.id == span_id), None)

    def scalar_metrics_by_trace_ids(self, trace_ids, *, project_id):
        self.calls.append(("names",))
        return self._held(trace_ids[0], [project_id])

    def list_by_trace(self, trace_id, *, project_id, limit):
        self.calls.append(("list_by_trace", limit))
        return self._held(trace_id, [project_id])[:limit]


def _span(trace_id, project, span_id, *, parent="caller-span", name=None, second=0):
    return replace(
        ch_span(
            trace_id,
            str(project.pk),
            {},
            "{}",
            start=SPAN_START + timedelta(seconds=second),
        ),
        id=span_id,
        parent_span_id=parent,
        name=name or span_id,
        input=f"input of {span_id}",
        output=f"output of {span_id}",
    )


@pytest.fixture
def install(monkeypatch):
    """Serve ``spans`` as the span store, and stub what the tools start."""
    monkeypatch.setattr(
        ExploreTraceTool, "_run_chauffeur", lambda self, summary: {"sub_flows": []}
    )
    for path in (
        "tracer.queries.deep_analysis_state.clear",
        "tracer.queries.error_analysis.TraceErrorAnalysisDB"
        ".ingest_trace_error_embeddings",
        "tracer.tasks.error_analysis.cluster_project_errors.delay",
    ):
        monkeypatch.setattr(path, Mock())

    def store_of(*spans):
        store = _Store(list(spans))
        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: store)
        return store

    return store_of


def _run_all(trace_id, span_id, tool_context):
    params = {
        "explore_trace_legacy": {"trace_id": trace_id},
        "read_trace_span": {"trace_id": trace_id, "span_id": span_id},
        "submit_trace_finding": finding_params(trace_id),
        "submit_trace_scores": score_params(trace_id),
    }
    return {name: run_tool(name, params[name], tool_context) for name in params}


def test_every_tool_opens_a_trace_with_no_stored_root(tool_context, install):
    make_project(tool_context, name="Another Project")
    project = make_project(tool_context)
    trace_id = str(uuid.uuid4())
    install(_span(trace_id, project, "child"))

    results = _run_all(trace_id, "child", tool_context)

    for name, result in results.items():
        assert not result.is_error, (name, result.content)
    assert "output of child" in results["read_trace_span"].content
    assert results["explore_trace_legacy"].data["total_spans"] == 1
    (analysis,) = TraceErrorAnalysis.objects.filter(trace_id=trace_id)
    assert analysis.project_id == project.pk
    assert analysis.overall_score == 2.0


def test_every_tool_refuses_a_rootless_trace_two_projects_hold(tool_context, install):
    trace_id = str(uuid.uuid4())
    install(
        _span(trace_id, make_project(tool_context, name="Alpha"), "child"),
        _span(trace_id, make_project(tool_context, name="Beta"), "child"),
    )

    for name, result in _run_all(trace_id, "child", tool_context).items():
        assert result.is_error, name
        assert result.error_code == "VALIDATION_ERROR", (name, result.content)
        assert "more than one project" in result.content
    assert not TraceErrorAnalysis.objects.filter(trace_id=trace_id).exists()


def test_a_trace_two_services_share_belongs_to_the_project_of_its_root(
    tool_context, install
):
    trace_id = str(uuid.uuid4())
    caller = make_project(tool_context, name="Caller")
    install(
        _span(trace_id, caller, "root", parent=""),
        _span(trace_id, make_project(tool_context, name="Callee"), "remote", second=1),
    )

    for name, result in _run_all(trace_id, "root", tool_context).items():
        assert not result.is_error, (name, result.content)
    (analysis,) = TraceErrorAnalysis.objects.filter(trace_id=trace_id)
    assert analysis.project_id == caller.pk


def test_read_trace_span_reads_the_span_and_never_the_whole_trace(
    tool_context, install
):
    project = make_project(tool_context)
    trace_id = str(uuid.uuid4())
    store = install(
        _span(trace_id, project, "root", parent=""),
        _span(trace_id, project, "child", parent="root", name="Search Tool"),
    )

    def read(span_id):
        store.calls.clear()
        return run_tool(
            "read_trace_span", {"trace_id": trace_id, "span_id": span_id}, tool_context
        )

    assert "output of child" in read("child").content
    assert store.calls == [("get", "child")]

    for asked in ("Search Tool", "search tool"):
        found = read(asked)
        assert found.data["span_id"] == "child"
        assert "output of child" in found.content
        assert store.calls == [("get", asked), ("names",), ("get", "child")]

    absent = read("absent")
    assert absent.is_error and absent.error_code == "NOT_FOUND"
    listed = absent.content.split("Valid span IDs", 1)[1]
    assert "`root`" in listed and "`child` — Search Tool" in listed
    assert store.calls == [("get", "absent"), ("names",)]


def test_a_twice_stored_span_is_counted_and_named_once(
    tool_context, install, monkeypatch
):
    """The names of a trace come one per stored row, so a span stored under two
    sort keys is there twice. It is one span, read or left out."""
    monkeypatch.setattr(
        "ai_tools.tools.tracing.explore_trace.EXPLORE_TRACE_MAX_SPANS", 2
    )
    project = make_project(tool_context)
    trace_id = str(uuid.uuid4())
    spans = [
        _span(trace_id, project, "root", parent=""),
        _span(trace_id, project, "child", parent="root", second=1),
        replace(
            _span(trace_id, project, "last", parent="root", second=2), status="ERROR"
        ),
    ]
    store = install(*spans)
    monkeypatch.setattr(
        store,
        "scalar_metrics_by_trace_ids",
        lambda trace_ids, *, project_id: [span for span in spans for _ in range(2)],
    )
    # The recording gate of a trace read in part has its own tests.
    monkeypatch.setattr(
        "ai_tools.tools.tracing.explore_trace._spans_content_as_served",
        lambda spans, *_args, **_kwargs: {id(span): {} for span in spans},
    )

    result = run_tool("explore_trace_legacy", {"trace_id": trace_id}, tool_context)

    assert not result.is_error, result.content
    assert result.data["total_spans"] == 3
    assert "Only the first 2 of 3 spans" in result.content
    assert "1 of the spans left out failed (ids: `last`)" in result.content

    absent = run_tool(
        "read_trace_span", {"trace_id": trace_id, "span_id": "absent"}, tool_context
    )
    assert absent.error_code == "NOT_FOUND"
    assert absent.content.count("`child`") == 1


def test_explore_trace_outlines_a_chain_deeper_than_the_recursion_limit(
    tool_context, install, monkeypatch
):
    monkeypatch.setattr(
        "ai_tools.tools.tracing.explore_trace.EXPLORE_TRACE_MAX_SPANS", 1500
    )
    project = make_project(tool_context)
    trace_id = str(uuid.uuid4())
    depth = 1500
    install(
        *(
            _span(
                trace_id,
                project,
                f"s{index}",
                parent=f"s{index - 1}" if index else "",
                second=index,
            )
            for index in range(depth)
        )
    )

    result = run_tool("explore_trace_legacy", {"trace_id": trace_id}, tool_context)

    assert not result.is_error, result.content
    assert result.data["total_spans"] == depth
    outline = result.content.split("### Span ID Reference", 1)[0]
    lines = [line for line in outline.splitlines() if "(ID: s" in line]
    assert len(lines) == depth
    assert lines[0].startswith("1  ")
    assert lines[-1].split("  ", 1)[0] == ".".join(["1"] * depth)


def test_explore_trace_outlines_every_span_once_whatever_its_parent_link():
    from types import SimpleNamespace

    spans = [
        SimpleNamespace(id=span_id, parent_span_id=parent)
        for span_id, parent in (
            # Listed before its parent, as a clock skew between services stores it.
            ("early-child", "root"),
            ("root", None),
            ("child", "root"),
            ("grandchild", "early-child"),
            ("orphan", "not-stored"),
            ("loop-a", "loop-b"),
            ("loop-b", "loop-a"),
        )
    ]

    roots = ExploreTraceTool._build_tree(spans)
    outlined = [(span.id, path) for span, path in ExploreTraceTool._walk(roots)]

    assert outlined == [
        ("root", "1"),
        ("early-child", "1.1"),
        ("grandchild", "1.1.1"),
        ("child", "1.2"),
        ("orphan", "2"),
        ("loop-a", "3"),
        ("loop-b", "3.1"),
    ]
