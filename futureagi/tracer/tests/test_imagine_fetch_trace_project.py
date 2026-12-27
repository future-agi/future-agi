"""The Imagine trace fetch reads a trace only inside the saved view's project.

Tests are synchronous and drive the activity with asyncio.run; transaction=True
commits fixture rows so the activity's own connection can see them.
"""

import asyncio
import uuid

from types import SimpleNamespace

import pytest
from temporalio.exceptions import ApplicationError

from model_hub.models.ai_model import AIModel
from tfc.temporal.imagine.activities import MAX_LISTED_SPANS, fetch_trace_data
from tfc.temporal.imagine.types import FetchTraceInput
from tracer.models.project import Project
from tracer.models.trace import Trace


def make_span(**overrides):
    defaults = {
        "id": "span-1",
        "trace_id": "00000000-0000-0000-0000-000000000001",
        "parent_span_id": "",
        "name": "span",
        "observation_type": "span",
        "latency_ms": 0,
        "cost": 0.0,
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "status": "OK",
        "status_message": "",
        "model": "",
        "input": "",
        "output": "",
        "attrs_string": {},
        "start_time": None,
        "end_time": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class RecordingReader:
    """A reader over one trace of ``spans``, that keeps each call. Every span is
    stored under two sort keys: the content read gives it once, the read of the
    whole trace's metrics once per stored row."""

    def __init__(self, spans=()):
        self.spans = list(spans)
        self.calls = []
        self.light_calls = []
        self.closed = False

    def list_by_trace_ids(self, trace_ids, *, project_id, include_heavy, limit):
        assert include_heavy is False
        self.calls.append((trace_ids, project_id, limit))
        return self.spans[:limit]

    def scalar_metrics_by_trace_ids(self, trace_ids, *, project_id):
        self.light_calls.append((trace_ids, project_id))
        return [span for span in self.spans for _ in range(2)]

    def close(self):
        self.closed = True


@pytest.fixture
def spans():
    """The spans of the trace a test's readers read; none by default."""
    return []


@pytest.fixture
def readers(monkeypatch, spans):
    created = []

    def fake_get_reader():
        reader = RecordingReader(spans)
        created.append(reader)
        return reader

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", fake_get_reader)
    return created


def create_trace(project):
    return Trace.objects.create(
        project=project,
        name="Imagine Fetch Trace",
        input={"prompt": "synthetic input"},
        output={"response": "synthetic output"},
    )


def run_fetch(trace_id, org_id, project_id):
    fetch_input = FetchTraceInput(
        trace_id=trace_id, org_id=org_id, project_id=project_id
    )
    return asyncio.run(fetch_trace_data(fetch_input))


@pytest.mark.django_db(transaction=True)
def test_fetch_reads_trace_in_view_project(
    observe_project,
    organization,
    readers,
):
    trace = create_trace(observe_project)

    context = run_fetch(str(trace.id), str(organization.id), str(observe_project.id))

    assert f"Trace ID: {trace.id}" in context
    assert len(readers) == 1
    assert readers[0].calls == [
        ([str(trace.id)], str(observe_project.id), MAX_LISTED_SPANS)
    ]
    assert readers[0].light_calls == []
    assert readers[0].closed


def make_spans(count):
    return [
        make_span(id=f"span-{i}", name=f"step-{i}", latency_ms=10, total_tokens=3)
        for i in range(count)
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("count", "said", "totals"),
    [
        (3, "Spans: 3\n", "Total: 10ms latency, 9 tokens"),
        (20, "Spans: 20\n", "Total: 10ms latency, 60 tokens"),
        (
            45,
            "Spans: 45 (the first 20 are listed)\n",
            "Total: 10ms latency, 135 tokens",
        ),
    ],
)
def test_fetch_lists_the_first_spans_and_counts_them_all(
    observe_project, organization, spans, readers, count, said, totals
):
    trace = create_trace(observe_project)
    spans.extend(make_spans(count))

    context = run_fetch(str(trace.id), str(organization.id), str(observe_project.id))

    assert said in context and totals in context
    listed = [line for line in context.splitlines() if "status=OK" in line]
    assert len(listed) == min(count, MAX_LISTED_SPANS)
    assert "1. step-0 " in listed[0]
    # The whole trace is only read without its spans' content, in its project.
    scope = ([str(trace.id)], str(observe_project.id))
    assert readers[0].light_calls == ([scope] if count >= MAX_LISTED_SPANS else [])
    assert readers[0].closed


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("root_ms", "parent"), [(8483, ""), (8283, "not-sent")])
def test_fetch_tells_the_traces_own_time_not_the_sum_of_nested_spans(
    observe_project, organization, spans, readers, root_ms, parent
):
    trace = create_trace(observe_project)
    spans.append(make_span(id="root", latency_ms=root_ms, parent_span_id=parent))
    for number, latency_ms in enumerate((8000, 100)):
        spans.append(
            make_span(id=f"s{number}", latency_ms=latency_ms, parent_span_id="root")
        )

    context = run_fetch(str(trace.id), str(organization.id), str(observe_project.id))

    assert f"Total: {root_ms}ms latency" in context


@pytest.mark.django_db(transaction=True)
def test_fetch_skips_trace_outside_view_project(
    observe_project,
    organization,
    workspace,
    readers,
):
    other_project = Project.no_workspace_objects.create(
        name="Imagine Fetch Sibling Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_trace = create_trace(other_project)

    with pytest.raises(ApplicationError) as refused:
        run_fetch(str(other_trace.id), str(organization.id), str(observe_project.id))

    assert refused.value.type == "TraceNotFound"
    assert refused.value.non_retryable
    assert readers == []


@pytest.mark.django_db(transaction=True)
def test_fetch_without_project_reads_nothing(
    observe_project,
    organization,
    readers,
):
    trace = create_trace(observe_project)

    with pytest.raises(ApplicationError) as refused:
        run_fetch(str(trace.id), str(organization.id), "")

    assert refused.value.non_retryable
    assert readers == []


@pytest.mark.django_db(transaction=True)
def test_fetch_nested_trace_does_not_double_count_latency(
    observe_project,
    organization,
    spans,
    readers,
):
    trace = create_trace(observe_project)
    spans.extend(
        [
            make_span(
                id="root",
                parent_span_id="",
                name="agent-run",
                observation_type="agent",
                latency_ms=2000,
                total_tokens=0,
            ),
            make_span(
                id="llm-1",
                parent_span_id="root",
                name="chat-completion",
                observation_type="llm",
                latency_ms=1800,
                total_tokens=100,
            ),
            *[
                make_span(
                    id=f"tool-{i}",
                    parent_span_id="root",
                    name=f"tool-{i}",
                    observation_type="tool",
                    latency_ms=50,
                    total_tokens=10,
                )
                for i in range(28)
            ],
        ]
    )

    context = run_fetch(str(trace.id), str(organization.id), str(observe_project.id))

    assert "Spans: 30 (the first 20 are listed)\n" in context
    assert "Total: 2000ms latency, 380 tokens" in context
    listed = [line for line in context.splitlines() if "status=OK" in line]
    assert len(listed) == MAX_LISTED_SPANS
    assert readers[0].closed


@pytest.mark.django_db(transaction=True)
def test_fetch_omits_total_on_duplicate_span_ids(
    observe_project,
    organization,
    spans,
    readers,
):
    trace = create_trace(observe_project)
    spans.extend(
        [
            make_span(id="dup-1", name="first", latency_ms=100, total_tokens=10),
            make_span(id="dup-1", name="second", latency_ms=200, total_tokens=20),
        ]
    )

    context = run_fetch(str(trace.id), str(organization.id), str(observe_project.id))

    assert "Spans: 2\n" in context
    assert "Total:" not in context
    assert readers[0].closed


@pytest.mark.django_db(transaction=True)
def test_fetch_reads_collector_only_trace_in_view_project(
    observe_project,
    organization,
    spans,
    readers,
    monkeypatch,
):
    from tracer.services.clickhouse.v2 import collector_tombstones

    collector_trace_id = str(uuid.uuid4())
    lookup_calls = []
    spans.extend(
        [
            make_span(
                id="root-1",
                name="collector-root",
                latency_ms=120,
                total_tokens=45,
                input="hello collector",
                output="world collector",
            ),
            make_span(
                id="child-1",
                parent_span_id="root-1",
                name="collector-tool",
                latency_ms=30,
                total_tokens=15,
            ),
        ]
    )

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)

    def fake_live_span_counts(project_id, trace_ids, **_kwargs):
        lookup_calls.append((str(project_id), list(trace_ids)))
        return {collector_trace_id: 2}

    monkeypatch.setattr(collector_tombstones, "live_span_counts", fake_live_span_counts)

    context = run_fetch(
        collector_trace_id, str(organization.id), str(observe_project.id)
    )

    assert f"Trace ID: {collector_trace_id}" in context
    assert f"Project: {observe_project.name}" in context
    assert "Spans: 2\n" in context
    assert "Total: 120ms latency, 60 tokens" in context
    assert "Input: hello collector" in context
    assert "Output: world collector" in context
    assert lookup_calls == [(str(observe_project.id), [collector_trace_id])]
    assert len(readers) == 1
    assert readers[0].calls == [
        ([collector_trace_id], str(observe_project.id), MAX_LISTED_SPANS)
    ]
    assert readers[0].closed


@pytest.mark.django_db(transaction=True)
def test_fetch_refuses_tombstoned_or_disappeared_collector_trace(
    observe_project,
    organization,
    readers,
    monkeypatch,
):
    from tracer.services.clickhouse.v2 import collector_tombstones

    trace_id = str(uuid.uuid4())
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        collector_tombstones, "live_span_counts", lambda *_args, **_kwargs: {}
    )

    with pytest.raises(ApplicationError) as refused:
        run_fetch(trace_id, str(organization.id), str(observe_project.id))

    assert refused.value.type == "TraceNotFound"
    assert refused.value.non_retryable
    assert readers == []

    monkeypatch.setattr(
        collector_tombstones,
        "live_span_counts",
        lambda *_args, **_kwargs: {trace_id: 1},
    )

    with pytest.raises(ApplicationError) as disappeared:
        run_fetch(trace_id, str(organization.id), str(observe_project.id))

    assert disappeared.value.type == "TraceNotFound"
    assert disappeared.value.non_retryable
    assert len(readers) == 1
    assert readers[0].closed
