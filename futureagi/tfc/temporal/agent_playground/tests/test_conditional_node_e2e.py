"""End-to-end Temporal workflow test for the real ConditionalRunner."""

import pytest
from asgiref.sync import sync_to_async

from agent_playground.models import ExecutionData, NodeExecution
from agent_playground.models.choices import NodeExecutionStatus, PortDirection
from agent_playground.services.engine.branching import BRANCH_NOT_TAKEN_REASON
from agent_playground.services.engine.node_runner import register_runner
from agent_playground.services.engine.runners.conditional import ConditionalRunner
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME
from tfc.temporal.agent_playground.tests.test_e2e_workflow import (
    _get_node_executions,
    run_workflow,
)

pytestmark = [pytest.mark.e2e, pytest.mark.xdist_group("temporal_e2e")]


@sync_to_async
def _get_conditional_branch_payload(graph_execution, branch_name: str):
    cond_exec = NodeExecution.no_workspace_objects.get(
        graph_execution=graph_execution, node__name="Cond"
    )
    data = ExecutionData.no_workspace_objects.get(
        node_execution=cond_exec,
        port__direction=PortDirection.OUTPUT,
        port__display_name=branch_name,
    )
    return data.payload


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("payload", "taken_node", "skipped_node", "taken_branch"),
    [
        ("refund", "A", "B", "if"),
        ("other", "B", "A", "else"),
    ],
)
async def test_conditional_node_e2e(
    workflow_environment,
    graph_builder,
    payload: str,
    taken_node: str,
    skipped_node: str,
    taken_branch: str,
) -> None:
    register_runner(CONDITIONAL_TEMPLATE_NAME, ConditionalRunner())

    in_node = graph_builder.add_node(
        "In",
        template_name="echo_template",
        inputs=["input1"],
        outputs=["output1"],
    )
    cond_node = graph_builder.add_node(
        "Cond",
        template_name=CONDITIONAL_TEMPLATE_NAME,
        inputs=["In.output1"],
        outputs=["if", "else"],
        config={
            "branches": [
                {
                    "id": "if",
                    "conditions": [
                        {
                            "left": "{{In.output1}}",
                            "operator": "==",
                            "right": "refund",
                        }
                    ],
                }
            ]
        },
    )
    a_node = graph_builder.add_node(
        "A",
        template_name="echo_template",
        inputs=["Cond.if"],
        outputs=["output1"],
    )
    b_node = graph_builder.add_node(
        "B",
        template_name="echo_template",
        inputs=["Cond.else"],
        outputs=["output1"],
    )

    graph_builder.add_edge(in_node, "output1", cond_node, "In.output1")
    graph_builder.add_edge(cond_node, "if", a_node, "Cond.if")
    graph_builder.add_edge(cond_node, "else", b_node, "Cond.else")

    version = await sync_to_async(graph_builder.build)()

    result, execution = await run_workflow(
        workflow_environment, version, {"input1": payload}
    )

    assert result.status == "SUCCESS"

    node_execs = await _get_node_executions(execution)
    assert node_execs["In"].status == NodeExecutionStatus.SUCCESS
    assert node_execs["Cond"].status == NodeExecutionStatus.SUCCESS
    assert node_execs[taken_node].status == NodeExecutionStatus.SUCCESS
    assert node_execs[skipped_node].status == NodeExecutionStatus.SKIPPED
    assert node_execs[skipped_node].error_message == BRANCH_NOT_TAKEN_REASON

    branch_payload = await _get_conditional_branch_payload(execution, taken_branch)
    assert branch_payload == {"In": {"output1": payload}}
