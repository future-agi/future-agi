"""The Imagine trace fetch reads a trace only inside the saved view's project.

Tests are synchronous and drive the activity with asyncio.run; transaction=True
commits fixture rows so the activity's own connection can see them.
"""

import asyncio

import pytest
from temporalio.exceptions import ApplicationError

from model_hub.models.ai_model import AIModel
from tfc.temporal.imagine.activities import MAX_LISTED_SPANS, fetch_trace_data
from tfc.temporal.imagine.types import FetchTraceInput
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests.trajectory_consumer_support import span as make_span


class RecordingReader:
    """A reader over one trace of ``spans``, that keeps each call. Every span is
    stored under two sort keys: the content read gives it once, the read of the
    whole trace's metrics once per stored row."""

    def __init__(self, spans=()):
        self.spans = list(spans)
        self.calls = []
        self.light_calls = []
        self.closed = False

    def list_by_trace(self, trace_id, *, project_id, include_heavy, limit):
        assert include_heavy is False
        self.calls.append((trace_id, project_id, limit))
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
        (str(trace.id), str(observe_project.id), MAX_LISTED_SPANS)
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
        (3, "Spans: 3\n", "Total: 30ms latency, 9 tokens"),
        (20, "Spans: 20\n", "Total: 200ms latency, 60 tokens"),
        (
            45,
            "Spans: 45 (the first 20 are listed)\n",
            "Total: 450ms latency, 135 tokens",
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
