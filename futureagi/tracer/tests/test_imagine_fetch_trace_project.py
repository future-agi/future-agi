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
    """A reader over one trace of ``spans``, that keeps each call."""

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
        return self.spans

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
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

    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", fake_get_reader)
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
    # The store is only asked about the view's own project.
    assert [
        project_id for reader in readers for _, project_id, _ in reader.calls
    ] == [str(observe_project.id)]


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


