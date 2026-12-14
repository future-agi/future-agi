"""The Imagine trace fetch reads a trace only inside the saved view's project.

Tests are synchronous and drive the activity with asyncio.run; transaction=True
commits fixture rows so the activity's own connection can see them.
"""

import asyncio

import pytest
from temporalio.exceptions import ApplicationError

from model_hub.models.ai_model import AIModel
from tfc.temporal.imagine.activities import fetch_trace_data
from tfc.temporal.imagine.types import FetchTraceInput
from tracer.models.project import Project
from tracer.models.trace import Trace


class RecordingReader:
    def __init__(self):
        self.calls = []
        self.closed = False

    def list_by_trace(self, trace_id, project_id=None):
        self.calls.append((trace_id, project_id))
        return []

    def close(self):
        self.closed = True


@pytest.fixture
def readers(monkeypatch):
    created = []

    def fake_get_reader():
        reader = RecordingReader()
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
    assert readers[0].calls == [(str(trace.id), str(observe_project.id))]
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
