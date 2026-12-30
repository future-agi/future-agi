"""A run that lacks an input ends with an error that names it.

The synchronous activity bodies are called directly against the test database,
in the order a workflow calls them.
"""

from unittest.mock import patch

import pytest

from agent_playground.models import (
    ExecutionData,
    GraphExecution,
    GraphVersion,
    NodeExecution,
    Port,
)
from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    PortDirection,
)
from agent_playground.services.dataset_bridge import execute_rows
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.temporal.agent_playground.activities import (
    _analyze_graph_sync,
    _get_ready_nodes_sync,
    _inject_inputs_sync,
)
from tfc.temporal.agent_playground.tests.conftest import GraphBuilder

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def version(organization, workspace, user):
    """ "Ask" needs a question and a tone; "Answer" needs the output of "Ask"."""
    builder = GraphBuilder(organization, workspace, user).set_name("Inputs")
    ask = builder.add_node("Ask", inputs=["question", "tone"], outputs=["text"])
    answer = builder.add_node("Answer", inputs=["text"], outputs=["result"])
    builder.add_edge(ask, "text", answer, "text")
    version = builder.build()
    Port.no_workspace_objects.filter(
        node__graph_version=version, direction=PortDirection.INPUT
    ).update(data_schema={"type": "string"})
    return version


def _start(version, payload):
    run = GraphExecution.no_workspace_objects.create(
        graph_version=version, input_payload=payload
    )
    topology = _analyze_graph_sync(str(version.id), str(run.id)).get("topology_data")
    result = _inject_inputs_sync(str(run.id), str(version.id), payload, topology)
    run.refresh_from_db()
    return run, topology, result


@pytest.mark.parametrize(
    "tone_type,payload,problem",
    [
        # An empty dataset cell arrives as None.
        (
            "string",
            {"question": None, "tone": "calm"},
            "Missing required input: 'question'",
        ),
        (
            "string",
            {"question": None, "tone": None},
            "Missing required inputs: 'question', 'tone'",
        ),
        # A text input takes any value as its JSON text, so only another type refuses.
        (
            "integer",
            {"question": "Why?", "tone": "calm"},
            "Invalid value for input: 'tone' "
            "(the value does not match the type the node expects)",
        ),
    ],
)
def test_empty_or_wrong_value_is_named_at_once(version, tone_type, payload, problem):
    Port.no_workspace_objects.filter(
        node__graph_version=version, display_name="tone"
    ).update(data_schema={"type": tone_type})
    run, topology, injected = _start(version, payload)
    assert injected["status"] == "SUCCESS"

    ready = _get_ready_nodes_sync(str(run.id), str(version.id), topology)

    ((node_id, reason),) = ready["skip_nodes"]
    assert reason == problem
    assert ready["ready_node_ids"] == []
    # Only the node behind it still waits; nothing is left to be called a deadlock.
    assert node_id not in ready["pending_node_ids"]
    assert ready["branch_skip_node_ids"] == []


def test_cleared_dataset_cell_is_named_as_missing(
    version, organization, workspace, user
):
    """A cell filled and then cleared ends like one that was never filled."""
    dataset = Dataset.no_workspace_objects.create(
        name="Inputs", organization=organization, workspace=workspace, user=user
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    for name, value in (("question", ""), ("tone", "calm")):
        column = Column.no_workspace_objects.create(
            name=name, data_type="text", dataset=dataset, source="OTHERS"
        )
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=column, value=value
        )
    with patch(
        "agent_playground.services.dataset_bridge.start_graph_execution",
        return_value="run",
    ) as start:
        execute_rows(version, dataset)

    run, topology, _ = _start(version, start.call_args.kwargs["input_payload"])
    ready = _get_ready_nodes_sync(str(run.id), str(version.id), topology)

    ((_, reason),) = ready["skip_nodes"]
    assert reason == "Missing required input: 'question'"
    assert ready["ready_node_ids"] == []


def test_complete_inputs_run(version):
    run, topology, _ = _start(version, {"question": "Why?", "tone": ""})
    ready = _get_ready_nodes_sync(str(run.id), str(version.id), topology)
    assert len(ready["ready_node_ids"]) == 1
    assert ready["skip_nodes"] == []


def test_absent_input_fails_the_run_instead_of_leaving_it_pending(version):
    run, _, result = _start(version, {"tone": "calm"})

    assert result["status"] == "FAILED"
    assert "Missing required input: 'question'" in result["error"]
    assert run.status == GraphExecutionStatus.FAILED
    assert "Missing required input: 'question'" in run.error_message
    assert run.completed_at is not None


def test_version_that_cannot_be_analyzed_fails_the_run(version):
    empty = GraphVersion.no_workspace_objects.create(
        graph=version.graph, version_number=9, status=GraphVersionStatus.INACTIVE
    )
    run = GraphExecution.no_workspace_objects.create(graph_version=empty)

    result = _analyze_graph_sync(str(empty.id), str(run.id))

    assert result["status"] == "FAILED"
    run.refresh_from_db()
    assert run.status == GraphExecutionStatus.FAILED
    assert run.error_message == result["error"]


def test_a_run_that_already_ended_keeps_its_result(version):
    run = GraphExecution.no_workspace_objects.create(
        graph_version=version, status=GraphExecutionStatus.CANCELLED
    )
    _inject_inputs_sync(str(run.id), str(version.id), {}, {})
    run.refresh_from_db()
    assert run.status == GraphExecutionStatus.CANCELLED
    assert not NodeExecution.no_workspace_objects.filter(graph_execution=run).exists()
    assert not ExecutionData.no_workspace_objects.exists()
