"""A retry of the module node's setup step finds the child run it already made.

Temporal runs an activity again after a worker crash or a timeout, also when the
first attempt had committed its work and only its answer was lost. The setup
step creates the child run, so a second attempt that made another one would
leave the first as a run nobody starts. It returns the child run of the module
node's run instead, and leaves it as it is.
"""

import pytest

from agent_playground.models import ExecutionData, GraphExecution, NodeExecution
from agent_playground.models.choices import (
    GraphExecutionStatus,
    NodeExecutionStatus,
)
from tfc.temporal.agent_playground.tests.test_run_start_reference_check import (
    CHILD_NAME,
    _graph,
    _inject,
    _module_run,
    _setup,
    _start,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def module_chain(organization, workspace, user):
    """Active versions: "Top Graph" links "Middle Graph", which links the child."""
    child = _graph(organization, workspace, user, CHILD_NAME)
    middle = _graph(organization, workspace, user, "Middle Graph", link=child)
    top = _graph(organization, workspace, user, "Top Graph", link=middle)
    return {"child": child, "middle": middle, "top": top}


def _set_up_once(module_chain):
    run, topology_data = _start(module_chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    result, node = _setup(run, topology_data)
    assert result["status"] == "SUCCESS", result
    return run, topology_data, node, result


def _children(run):
    return GraphExecution.no_workspace_objects.filter(
        parent_node_execution__graph_execution=run
    )


def test_a_second_setup_returns_the_child_run_of_the_first(module_chain):
    run, topology_data, node, first = _set_up_once(module_chain)
    stored = ExecutionData.all_objects.filter(
        node_execution=_module_run(run, node)
    ).count()

    second, _ = _setup(run, topology_data)

    assert second["status"] == "SUCCESS"
    assert second["child_graph_execution_id"] == first["child_graph_execution_id"]
    assert second["child_graph_version_id"] == first["child_graph_version_id"]
    assert second["input_payload"] == first["input_payload"]
    assert _children(run).count() == 1
    # The inputs the first attempt stored are not stored again.
    assert (
        ExecutionData.all_objects.filter(node_execution=_module_run(run, node)).count()
        == stored
    )


def test_a_retry_after_the_child_run_started_returns_it_and_does_not_reset_it(
    module_chain,
):
    run, topology_data, node, first = _set_up_once(module_chain)
    child = GraphExecution.no_workspace_objects.get(
        id=first["child_graph_execution_id"]
    )
    GraphExecution.no_workspace_objects.filter(id=child.id).update(
        status=GraphExecutionStatus.RUNNING, started_at=child.created_at
    )
    child_node = child.graph_version.nodes.get(name="M")
    NodeExecution.no_workspace_objects.create(
        graph_execution=child, node=child_node, status=NodeExecutionStatus.SUCCESS
    )
    module_run = _module_run(run, node)

    second, _ = _setup(run, topology_data)

    assert second["status"] == "SUCCESS"
    assert second["child_graph_execution_id"] == str(child.id)
    after = GraphExecution.no_workspace_objects.get(id=child.id)
    assert after.status == GraphExecutionStatus.RUNNING
    assert after.started_at == child.created_at
    assert after.input_payload == child.input_payload
    assert NodeExecution.no_workspace_objects.filter(graph_execution=child).count() == 1
    # The module node's own row is not restarted either.
    assert _module_run(run, node).started_at == module_run.started_at
    assert _children(run).count() == 1


def test_a_retry_whose_child_run_is_of_another_version_fails_and_changes_nothing(
    module_chain,
):
    run, topology_data, node, first = _set_up_once(module_chain)
    child_id = first["child_graph_execution_id"]
    # The child run the first attempt made is of a version the run no longer names.
    GraphExecution.no_workspace_objects.filter(id=child_id).update(
        graph_version=module_chain["top"]
    )

    second, _ = _setup(run, topology_data)

    assert second["status"] == "FAILED"
    assert second["child_graph_execution_id"] == ""
    assert "another version" in second["error"]
    child = GraphExecution.no_workspace_objects.get(id=child_id)
    assert child.graph_version_id == module_chain["top"].id
    assert child.status == GraphExecutionStatus.PENDING
    assert _children(run).count() == 1
    module_run = _module_run(run, node)
    assert module_run.status == NodeExecutionStatus.FAILED
    assert module_run.error_message == second["error"]


def test_a_setup_that_failed_before_its_commit_leaves_no_child_run_for_the_retry(
    module_chain, monkeypatch
):
    run, topology_data = _start(module_chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"

    def store_fails(**_kwargs):
        raise RuntimeError("storage broke")

    with monkeypatch.context() as patched:
        patched.setattr(
            "agent_playground.services.engine.store_node_inputs", store_fails
        )
        first, _node = _setup(run, topology_data)

    assert first["status"] == "FAILED"
    assert _children(run).count() == 0

    second, _node = _setup(run, topology_data)

    assert second["status"] == "SUCCESS"
    assert _children(run).count() == 1
