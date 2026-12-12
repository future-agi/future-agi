"""Tests for agent playground Temporal client dispatch state handling."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from django.db import transaction

from agent_playground.models import GraphExecution
from agent_playground.models.choices import GraphExecutionStatus, NodeType
from agent_playground.models.node import Node
from agent_playground.services.engine import GraphAnalyzer
from agent_playground.utils.cascade_delete import cascade_soft_delete_graph
from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE
from tfc.temporal.agent_playground import client
from tfc.temporal.agent_playground.client import (
    GraphExecutionWorkflowStartError,
    start_graph_execution,
    start_graph_execution_async,
)


@pytest.mark.unit
def test_start_graph_execution_marks_failed_when_temporal_start_raises(
    active_graph_version,
):
    with patch(
        "tfc.temporal.agent_playground.client.start_workflow_sync",
        side_effect=TimeoutError("temporal unavailable"),
    ):
        with pytest.raises(GraphExecutionWorkflowStartError) as exc_info:
            start_graph_execution(
                graph_version_id=str(active_graph_version.id),
                input_payload={"topic": "hello"},
            )

    graph_execution = GraphExecution.no_workspace_objects.get(
        id=exc_info.value.graph_execution_id
    )
    assert graph_execution.status == GraphExecutionStatus.FAILED
    assert graph_execution.input_payload == {"topic": "hello"}
    assert graph_execution.started_at is not None
    assert graph_execution.completed_at is not None
    assert "Failed to start graph execution workflow" in graph_execution.error_message
    assert "temporal unavailable" in graph_execution.error_message


@pytest.mark.unit
@pytest.mark.parametrize(
    "case", ["other-org", "deleted-version", "deleted-graph", "nested-other-org"]
)
def test_start_refuses_a_version_whose_link_may_not_be_used(
    active_graph_version, hold_unusable_link, case
):
    """No run is created or dispatched while a link of the version, at any
    depth, may not be used or its version is gone; the error is the fixed
    message only, the same in every case."""
    hold_unusable_link(active_graph_version, case)

    with patch.object(client, "start_workflow_sync") as start:
        with pytest.raises(ValueError) as exc_info:
            start_graph_execution(str(active_graph_version.id), {})

    assert str(exc_info.value) == REFERENCE_NOT_FOUND_MESSAGE
    start.assert_not_called()
    runs = GraphExecution.all_objects.filter(graph_version=active_graph_version)
    assert not runs.exists()


@pytest.mark.unit
def test_start_dispatches_a_version_whose_links_may_be_used(
    active_graph_version, active_referenced_graph_version, store_reference
):
    """A version whose links may all be used gets its run and dispatch."""
    node = Node(
        graph_version=active_graph_version, type=NodeType.SUBGRAPH, name="Linked"
    )
    node.save(skip_validation=True)
    store_reference(node, active_referenced_graph_version)

    with patch.object(client, "start_workflow_sync") as start:
        execution_id = start_graph_execution(str(active_graph_version.id), {})

    start.assert_called_once()
    run = GraphExecution.no_workspace_objects.get(id=execution_id)
    assert run.graph_version_id == active_graph_version.id
    assert run.status == GraphExecutionStatus.PENDING


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("in_flight", [False, True])
def test_deleted_execution_does_not_leave_a_running_workflow(
    active_graph_version, graph, monkeypatch, in_flight
):
    running = set()
    started = []
    create_execution = client._create_graph_execution

    def delete():
        with transaction.atomic():
            cascade_soft_delete_graph(graph)

    def admit(**kwargs):
        execution_id = create_execution(**kwargs)
        if not in_flight:
            delete()
        return execution_id

    def start(*, workflow_input, **kwargs):
        if in_flight:
            delete()  # The commit callback cannot yet find this workflow.
        started.append(workflow_input.graph_execution_id)
        running.add(workflow_input.graph_execution_id)

    def cancel(execution_id):
        if execution_id not in running:
            return False
        running.remove(execution_id)
        return True

    monkeypatch.setattr(client, "_create_graph_execution", admit)
    monkeypatch.setattr(client, "start_workflow_sync", start)
    monkeypatch.setattr(client, "cancel_graph_execution", cancel)
    monkeypatch.setattr(
        "agent_playground.utils.cascade_delete.cancel_graph_execution", cancel
    )
    if in_flight:
        execution_id = start_graph_execution(str(active_graph_version.pk), {})
        assert started == [execution_id]
    else:
        with pytest.raises(GraphExecutionWorkflowStartError):
            start_graph_execution(str(active_graph_version.pk), {})
        assert not started
    assert not running


@pytest.fixture
def child_topology_data(active_referenced_graph_version, node_template):
    Node.no_workspace_objects.create(
        graph_version=active_referenced_graph_version,
        type=NodeType.ATOMIC,
        name="Referenced Node",
        node_template=node_template,
    )
    return GraphAnalyzer.analyze(active_referenced_graph_version.pk).to_dict()


@pytest.fixture
def child_execution(active_referenced_graph_version, node_execution):
    return GraphExecution.no_workspace_objects.create(
        graph_version=active_referenced_graph_version,
        parent_node_execution=node_execution,
    )


@pytest.mark.django_db(transaction=True)
def test_late_child_start_stops_before_input_injection(
    graph, child_execution, child_topology_data
):
    from tfc.temporal.agent_playground.activities import _inject_inputs_sync

    with (
        patch("agent_playground.utils.cascade_delete.cancel_graph_execution"),
        transaction.atomic(),
    ):
        cascade_soft_delete_graph(graph)
    with (
        patch.object(client, "cancel_graph_execution") as cancel,
        patch("agent_playground.services.engine.inject_graph_inputs") as inject,
    ):
        result = _inject_inputs_sync(
            str(child_execution.pk),
            str(child_execution.graph_version_id),
            {},
            child_topology_data,
        )
    cancel.assert_called_once_with(str(child_execution.pk))
    inject.assert_not_called()
    assert result["status"] == "FAILED"


@pytest.mark.django_db(transaction=True)
def test_live_child_start_reaches_input_injection(child_execution, child_topology_data):
    from tfc.temporal.agent_playground.activities import _inject_inputs_sync

    with (
        patch.object(client, "cancel_graph_execution") as cancel,
        patch("agent_playground.services.engine.inject_graph_inputs") as inject,
    ):
        result = _inject_inputs_sync(
            str(child_execution.pk),
            str(child_execution.graph_version_id),
            {},
            child_topology_data,
        )
    cancel.assert_not_called()
    inject.assert_called_once()
    assert result["status"] == "SUCCESS"


@pytest.mark.unit
@pytest.mark.django_db(transaction=True)
def test_start_graph_execution_async_marks_failed_when_temporal_start_raises(
    active_graph_version,
):
    with patch(
        "tfc.temporal.agent_playground.client.start_workflow_async",
        new=AsyncMock(side_effect=TimeoutError("temporal unavailable")),
    ):
        with pytest.raises(GraphExecutionWorkflowStartError) as exc_info:
            asyncio.run(
                start_graph_execution_async(
                    graph_version_id=str(active_graph_version.id),
                    input_payload={"topic": "hello"},
                )
            )

    graph_execution = GraphExecution.no_workspace_objects.get(
        id=exc_info.value.graph_execution_id
    )
    assert graph_execution.status == GraphExecutionStatus.FAILED
    assert graph_execution.input_payload == {"topic": "hello"}
    assert graph_execution.started_at is not None
    assert graph_execution.completed_at is not None
    assert "Failed to start graph execution workflow" in graph_execution.error_message
    assert "temporal unavailable" in graph_execution.error_message
