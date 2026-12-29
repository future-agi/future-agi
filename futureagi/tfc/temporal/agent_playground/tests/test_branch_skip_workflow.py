"""End-to-end Temporal workflow tests for conditional branch-not-taken skips."""

from typing import Any

import pytest
from asgiref.sync import sync_to_async

from agent_playground.models import ExecutionData, Port
from agent_playground.models.choices import NodeExecutionStatus, PortDirection
from agent_playground.services.engine.branching import BRANCH_NOT_TAKEN_REASON
from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.services.engine.output_sink import get_sink
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME
from tfc.temporal.agent_playground.tests.conftest import GraphBuilder
from tfc.temporal.agent_playground.tests.test_e2e_workflow import (
    _get_node_executions,
    run_workflow,
    run_workflow_with_sinks,
)
from tfc.temporal.agent_playground.types import OutputSinkConfig

pytestmark = [pytest.mark.e2e, pytest.mark.xdist_group("temporal_e2e")]


class StubConditionalRunner(BaseNodeRunner):
    """Stub conditional runner that routes to config["take"]."""

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        return {config["take"]: {"seen": sorted(inputs)}}


class StrictRunner(BaseNodeRunner):
    """Runner that requires every key in config["require"] to be present in inputs."""

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        missing = [k for k in config["require"] if k not in inputs]
        if missing:
            raise ValueError(f"Missing required inputs: {missing}")
        return {"out": dict(inputs)}


@pytest.fixture(autouse=True)
def _register_branch_runners(register_mock_runners):
    register_runner(CONDITIONAL_TEMPLATE_NAME, StubConditionalRunner())
    register_runner("strict_template", StrictRunner())


@sync_to_async
def _get_stored_input(node_exec, port_name: str):
    return ExecutionData.no_workspace_objects.get(
        node_execution=node_exec,
        port__display_name=port_name,
    ).payload


@pytest.mark.django_db(transaction=True)
class TestBranchSkipWorkflow:
    async def test_untaken_branch_skipped_run_succeeds(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        assert result.error is None
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["B"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["B"].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_transitive_skip(self, workflow_environment, graph_builder):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        node_c = graph_builder.add_node("C", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")
        graph_builder.add_edge(node_b, "out", node_c, "in")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        assert result.error is None
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["B"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["B"].error_message == BRANCH_NOT_TAKEN_REASON
        assert node_execs["C"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["C"].error_message == BRANCH_NOT_TAKEN_REASON

    @pytest.mark.parametrize("take", ["if", "else"])
    async def test_merge_runs_with_empty_input(
        self, workflow_environment, graph_builder, take
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": take},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        merge = graph_builder.add_node(
            "M",
            template_name="strict_template",
            inputs=["p1", "p2"],
            outputs=["out"],
            config={"require": ["p1", "p2"]},
        )
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")
        graph_builder.add_edge(node_a, "out", merge, "p1")
        graph_builder.add_edge(node_b, "out", merge, "p2")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        assert result.error is None
        node_execs = await _get_node_executions(execution)
        assert node_execs["M"].status == NodeExecutionStatus.SUCCESS

        if take == "if":
            assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
            assert node_execs["B"].status == NodeExecutionStatus.SKIPPED
            assert await _get_stored_input(node_execs["M"], "p2") == ""
            assert await _get_stored_input(node_execs["M"], "p1") == {"seen": ["in"]}
        else:
            assert node_execs["B"].status == NodeExecutionStatus.SUCCESS
            assert node_execs["A"].status == NodeExecutionStatus.SKIPPED
            assert await _get_stored_input(node_execs["M"], "p1") == ""
            assert await _get_stored_input(node_execs["M"], "p2") == {"seen": ["in"]}

    async def test_dead_plus_live_non_branch_skipped(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_x = graph_builder.add_node(
            "X",
            template_name="strict_template",
            inputs=["live", "dead"],
            outputs=["out"],
            config={"require": ["live", "dead"]},
        )
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(src, "out", node_x, "live")
        graph_builder.add_edge(cond, "else", node_x, "dead")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["X"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["X"].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_failure_on_taken_branch_fails_run(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node(
            "A", template_name="fail_template", inputs=["in"], outputs=["out"]
        )
        node_d = graph_builder.add_node("D", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(node_a, "out", node_d, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "FAILED"
        assert result.error == "One or more nodes failed"
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.FAILED
        assert node_execs["D"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["D"].error_message != BRANCH_NOT_TAKEN_REASON
        assert node_execs["B"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["B"].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_conditional_failure_fails_run(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "FAILED"
        node_execs = await _get_node_executions(execution)
        assert node_execs["Cond"].status == NodeExecutionStatus.FAILED
        assert node_execs["A"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["B"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["A"].error_message != BRANCH_NOT_TAKEN_REASON
        assert node_execs["B"].error_message != BRANCH_NOT_TAKEN_REASON

    async def test_nested_conditional_skipped(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond1 = graph_builder.add_node(
            "Cond1",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        cond2 = graph_builder.add_node(
            "Cond2",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_c = graph_builder.add_node("C", inputs=["in"], outputs=["out"])
        node_d = graph_builder.add_node("D", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond1, "in")
        graph_builder.add_edge(cond1, "if", node_a, "in")
        graph_builder.add_edge(cond1, "else", cond2, "in")
        graph_builder.add_edge(cond2, "if", node_c, "in")
        graph_builder.add_edge(cond2, "else", node_d, "in")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
        for name in ("Cond2", "C", "D"):
            assert node_execs[name].status == NodeExecutionStatus.SKIPPED
            assert node_execs[name].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_other_conditional_does_not_revive(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond1 = graph_builder.add_node(
            "Cond1",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["output1"])
        cond2 = graph_builder.add_node(
            "Cond2",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "else"},
        )
        node_c = graph_builder.add_node("C", inputs=["in"], outputs=["out"])
        node_x = graph_builder.add_node(
            "X",
            template_name="strict_template",
            inputs=["from_c2", "from_a"],
            outputs=["out"],
            config={"require": ["from_c2", "from_a"]},
        )
        graph_builder.add_edge(src, "out", cond1, "in")
        graph_builder.add_edge(cond1, "if", node_a, "in")
        graph_builder.add_edge(node_a, "output1", cond2, "in")
        graph_builder.add_edge(cond2, "else", node_c, "in")
        graph_builder.add_edge(cond2, "if", node_x, "from_c2")
        graph_builder.add_edge(node_a, "output1", node_x, "from_a")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["Cond2"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["C"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["X"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["X"].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_unrelated_conditionals_merge_skipped(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        c1 = graph_builder.add_node(
            "C1",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "else"},
        )
        c2 = graph_builder.add_node(
            "C2",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_a2 = graph_builder.add_node("A2", inputs=["in"], outputs=["out"])
        node_y = graph_builder.add_node("Y", inputs=["in"], outputs=["out"])
        node_y2 = graph_builder.add_node("Y2", inputs=["in"], outputs=["out"])
        merge = graph_builder.add_node(
            "M",
            template_name="strict_template",
            inputs=["p1", "p2"],
            outputs=["out"],
            config={"require": ["p1", "p2"]},
        )
        graph_builder.add_edge(src, "out", c1, "in")
        graph_builder.add_edge(src, "out", c2, "in")
        graph_builder.add_edge(c1, "if", node_a, "in")
        graph_builder.add_edge(c1, "else", node_a2, "in")
        graph_builder.add_edge(c2, "if", node_y, "in")
        graph_builder.add_edge(c2, "else", node_y2, "in")
        graph_builder.add_edge(node_a, "out", merge, "p1")
        graph_builder.add_edge(node_y, "out", merge, "p2")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        node_execs = await _get_node_executions(execution)
        assert node_execs["A2"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["Y"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["A"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["Y2"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["M"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["M"].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_default_does_not_revive_dead_input(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")

        version = await sync_to_async(graph_builder.build)()
        await Port.no_workspace_objects.filter(
            node__graph_version=version,
            node__name="B",
            direction=PortDirection.INPUT,
        ).aupdate(default_value="fallback")

        result, execution = await run_workflow(
            workflow_environment, version, {"user_input": "hello"}
        )

        assert result.status == "SUCCESS"
        node_execs = await _get_node_executions(execution)
        assert node_execs["A"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["B"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["B"].error_message == BRANCH_NOT_TAKEN_REASON

    async def test_sink_called_skipped_for_branch(
        self, workflow_environment, graph_builder
    ):
        src = graph_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        cond = graph_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        node_a = graph_builder.add_node("A", inputs=["in"], outputs=["out"])
        node_b = graph_builder.add_node("B", inputs=["in"], outputs=["out"])
        graph_builder.add_edge(src, "out", cond, "in")
        graph_builder.add_edge(cond, "if", node_a, "in")
        graph_builder.add_edge(cond, "else", node_b, "in")

        version = await sync_to_async(graph_builder.build)()
        result, execution = await run_workflow_with_sinks(
            workflow_environment,
            version,
            {"user_input": "hello"},
            primary_output_sink=OutputSinkConfig(name="mock_sink"),
        )

        assert result.status == "SUCCESS"
        node_execs = await _get_node_executions(execution)
        sink = get_sink("mock_sink")
        skipped_calls = [
            c for c in sink.calls if c.node_id == str(node_execs["B"].node_id)
        ]
        assert [c.status for c in skipped_calls] == ["SKIPPED"]
        assert skipped_calls[0].metadata["error"] == BRANCH_NOT_TAKEN_REASON
        taken_calls = [
            c for c in sink.calls if c.node_id == str(node_execs["A"].node_id)
        ]
        assert [c.status for c in taken_calls] == ["SUCCESS"]

    async def test_subgraph_untaken_exposed_output_fails_parent(
        self, workflow_environment, organization, workspace, user
    ):
        """Pins v1 limitation: branch death does not propagate across a subgraph boundary."""
        child_builder = GraphBuilder(organization, workspace, user)
        child_builder.set_name("Child Conditional Module")
        cond = child_builder.add_node(
            "Cond",
            template_name=CONDITIONAL_TEMPLATE_NAME,
            inputs=["in1"],
            outputs=["if", "else"],
            config={"take": "if"},
        )
        child_a = child_builder.add_node("ChildA", inputs=["in"], outputs=["if_out"])
        child_b = child_builder.add_node("ChildB", inputs=["in"], outputs=["else_out"])
        child_builder.add_edge(cond, "if", child_a, "in")
        child_builder.add_edge(cond, "else", child_b, "in")
        child_version = await sync_to_async(child_builder.build)(activate=True)

        parent_builder = GraphBuilder(organization, workspace, user)
        parent_builder.set_name("Parent Graph")
        src = parent_builder.add_node("In", inputs=["user_input"], outputs=["out"])
        mod = parent_builder.add_module_node(
            "Mod",
            ref_graph_version=child_version,
            inputs=["in1"],
            outputs=["if_out", "else_out"],
        )
        p1 = parent_builder.add_node("P1", inputs=["in"], outputs=["p1_out"])
        p2 = parent_builder.add_node("P2", inputs=["in"], outputs=["p2_out"])
        parent_builder.add_edge(src, "out", mod, "in1")
        parent_builder.add_edge(mod, "if_out", p1, "in")
        parent_builder.add_edge(mod, "else_out", p2, "in")
        parent_version = await sync_to_async(parent_builder.build)(activate=True)

        result, execution = await run_workflow(
            workflow_environment, parent_version, {"user_input": "hello"}
        )

        assert result.status == "FAILED"
        node_execs = await _get_node_executions(execution)
        assert node_execs["Mod"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["P1"].status == NodeExecutionStatus.SUCCESS
        assert node_execs["P2"].status == NodeExecutionStatus.SKIPPED
        assert node_execs["P2"].error_message is not None
        assert "produced no data" in node_execs["P2"].error_message
        assert node_execs["P2"].error_message != BRANCH_NOT_TAKEN_REASON
