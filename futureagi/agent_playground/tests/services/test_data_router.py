"""
Tests for store_node_inputs() in data_router module.
"""

import pytest

from agent_playground.models import (
    Edge,
    ExecutionData,
    GraphExecution,
    Node,
    NodeExecution,
    NodeTemplate,
    Port,
)
from agent_playground.models.choices import (
    GraphExecutionStatus,
    NodeExecutionStatus,
    NodeType,
    PortDirection,
    PortMode,
)
from agent_playground.models.node_connection import NodeConnection
from agent_playground.services.engine import (
    GraphAnalyzer,
    collect_node_inputs,
    store_node_inputs,
)
from agent_playground.services.engine.branching import (
    BRANCH_NOT_TAKEN_REASON,
    BRANCH_NOT_TAKEN_VALUE,
)
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME


@pytest.fixture
def graph_execution_for_routing(db, active_graph_version):
    """Create a GraphExecution for data routing tests."""
    return GraphExecution.no_workspace_objects.create(
        graph_version=active_graph_version,
        status=GraphExecutionStatus.RUNNING,
        input_payload={},
    )


@pytest.fixture
def two_node_chain(db, active_graph_version, node_template):
    """
    Create a two-node chain: A --edge--> B

    A has output port "response" (string schema).
    B has input port "text" (string schema) connected to A's output.
    B also has an unconnected input port "extra" (string schema).
    """
    node_a = Node.no_workspace_objects.create(
        graph_version=active_graph_version,
        node_template=node_template,
        name="Node A",
        config={},
        position={"x": 0, "y": 0},
    )
    output_port_a = Port.no_workspace_objects.create(
        node=node_a,
        key="response",
        display_name="response",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )

    node_b = Node.no_workspace_objects.create(
        graph_version=active_graph_version,
        node_template=node_template,
        name="Node B",
        config={},
        position={"x": 200, "y": 0},
    )
    input_port_b = Port.no_workspace_objects.create(
        node=node_b,
        key="text",
        display_name="text",
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )
    unconnected_port_b = Port.no_workspace_objects.create(
        node=node_b,
        key="extra",
        display_name="extra",
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )
    output_port_b = Port.no_workspace_objects.create(
        node=node_b,
        key="result",
        display_name="result",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )

    NodeConnection.no_workspace_objects.create(
        graph_version=active_graph_version,
        source_node=node_a,
        target_node=node_b,
    )

    edge = Edge.no_workspace_objects.create(
        graph_version=active_graph_version,
        source_port=output_port_a,
        target_port=input_port_b,
    )

    return {
        "node_a": node_a,
        "node_b": node_b,
        "output_port_a": output_port_a,
        "input_port_b": input_port_b,
        "unconnected_port_b": unconnected_port_b,
        "output_port_b": output_port_b,
        "edge": edge,
    }


@pytest.fixture
def schema_mismatch_chain(db, active_graph_version, node_template):
    """
    Create a chain where output port has string schema but input port expects integer.

    A (output: string) --edge--> B (input: integer)
    """
    node_a = Node.no_workspace_objects.create(
        graph_version=active_graph_version,
        node_template=node_template,
        name="Node A",
        config={},
        position={"x": 0, "y": 0},
    )
    output_port_a = Port.no_workspace_objects.create(
        node=node_a,
        key="response",
        display_name="response",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )

    node_b = Node.no_workspace_objects.create(
        graph_version=active_graph_version,
        node_template=node_template,
        name="Node B",
        config={},
        position={"x": 200, "y": 0},
    )
    input_port_b = Port.no_workspace_objects.create(
        node=node_b,
        key="number_input",
        display_name="number_input",
        direction=PortDirection.INPUT,
        data_schema={"type": "integer"},
    )
    output_port_b = Port.no_workspace_objects.create(
        node=node_b,
        key="result",
        display_name="result",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )

    NodeConnection.no_workspace_objects.create(
        graph_version=active_graph_version,
        source_node=node_a,
        target_node=node_b,
    )

    Edge.no_workspace_objects.create(
        graph_version=active_graph_version,
        source_port=output_port_a,
        target_port=input_port_b,
    )

    return {
        "node_a": node_a,
        "node_b": node_b,
        "output_port_a": output_port_a,
        "input_port_b": input_port_b,
        "output_port_b": output_port_b,
    }


@pytest.mark.unit
class TestStoreNodeInputs:
    """Tests for store_node_inputs()."""

    def test_creates_execution_data_for_connected_input(
        self, db, two_node_chain, graph_execution_for_routing
    ):
        """Connected input port should get an ExecutionData record."""
        node_b = two_node_chain["node_b"]
        input_port_b = two_node_chain["input_port_b"]

        topology = GraphAnalyzer.analyze(graph_execution_for_routing.graph_version_id)

        node_execution_b = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_b,
            status=NodeExecutionStatus.RUNNING,
        )

        inputs = {"text": "hello world"}
        result = store_node_inputs(
            node_id=node_b.id,
            node_execution=node_execution_b,
            topology=topology,
            inputs=inputs,
        )

        assert result.all_valid is True
        assert len(result.routed_ports) == 1
        assert result.routed_ports[0].port_id == input_port_b.id
        assert result.routed_ports[0].port_key == "text"
        assert result.routed_ports[0].is_valid is True

        # Verify ExecutionData was created
        ed = ExecutionData.no_workspace_objects.get(
            node_execution=node_execution_b,
            port=input_port_b,
        )
        assert ed.payload == "hello world"
        assert ed.is_valid is True

    def test_skips_unconnected_input_ports(
        self, db, two_node_chain, graph_execution_for_routing
    ):
        """Unconnected input ports should NOT get ExecutionData from store_node_inputs."""
        node_b = two_node_chain["node_b"]
        unconnected_port_b = two_node_chain["unconnected_port_b"]

        topology = GraphAnalyzer.analyze(graph_execution_for_routing.graph_version_id)

        node_execution_b = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_b,
            status=NodeExecutionStatus.RUNNING,
        )

        inputs = {"text": "hello", "extra": "bonus"}
        result = store_node_inputs(
            node_id=node_b.id,
            node_execution=node_execution_b,
            topology=topology,
            inputs=inputs,
        )

        # Only the connected port should be stored
        assert len(result.routed_ports) == 1
        assert result.routed_ports[0].port_key == "text"

        # Unconnected port should have no ExecutionData
        assert not ExecutionData.no_workspace_objects.filter(
            node_execution=node_execution_b,
            port=unconnected_port_b,
        ).exists()

    def test_validates_against_input_port_schema(
        self, db, schema_mismatch_chain, graph_execution_for_routing
    ):
        """String value should fail validation against integer input port schema."""
        node_b = schema_mismatch_chain["node_b"]
        input_port_b = schema_mismatch_chain["input_port_b"]

        topology = GraphAnalyzer.analyze(graph_execution_for_routing.graph_version_id)

        node_execution_b = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_b,
            status=NodeExecutionStatus.RUNNING,
        )

        # Pass a string where integer is expected
        inputs = {"number_input": "not a number"}
        result = store_node_inputs(
            node_id=node_b.id,
            node_execution=node_execution_b,
            topology=topology,
            inputs=inputs,
        )

        assert result.all_valid is False
        assert len(result.routed_ports) == 1
        assert result.routed_ports[0].is_valid is False
        assert result.routed_ports[0].validation_errors is not None

        # Data is stored but marked invalid
        ed = ExecutionData.no_workspace_objects.get(
            node_execution=node_execution_b,
            port=input_port_b,
        )
        assert ed.is_valid is False
        assert ed.payload == "not a number"

    def test_no_connected_ports_returns_empty_result(
        self, db, active_graph_version, node_template, graph_execution_for_routing
    ):
        """Node with only unconnected ports returns empty result."""
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            name="Isolated Node",
            config={},
            position={"x": 0, "y": 0},
        )
        Port.no_workspace_objects.create(
            node=node,
            key="lonely_input",
            display_name="lonely_input",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )

        topology = GraphAnalyzer.analyze(active_graph_version.id)

        node_execution = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node,
            status=NodeExecutionStatus.RUNNING,
        )

        result = store_node_inputs(
            node_id=node.id,
            node_execution=node_execution,
            topology=topology,
            inputs={"lonely_input": "value"},
        )

        assert result.all_valid is True
        assert len(result.routed_ports) == 0

    def test_idempotent_on_repeated_calls(
        self, db, two_node_chain, graph_execution_for_routing
    ):
        """Calling store_node_inputs twice should update, not duplicate."""
        node_b = two_node_chain["node_b"]
        input_port_b = two_node_chain["input_port_b"]

        topology = GraphAnalyzer.analyze(graph_execution_for_routing.graph_version_id)

        node_execution_b = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_b,
            status=NodeExecutionStatus.RUNNING,
        )

        inputs = {"text": "first"}
        store_node_inputs(
            node_id=node_b.id,
            node_execution=node_execution_b,
            topology=topology,
            inputs=inputs,
        )

        # Call again with different value
        inputs = {"text": "second"}
        result = store_node_inputs(
            node_id=node_b.id,
            node_execution=node_execution_b,
            topology=topology,
            inputs=inputs,
        )

        assert result.all_valid is True
        assert len(result.routed_ports) == 1

        # Should have exactly one record, not two
        count = ExecutionData.no_workspace_objects.filter(
            node_execution=node_execution_b,
            port=input_port_b,
        ).count()
        assert count == 1

    def test_skips_missing_input_keys(
        self, db, two_node_chain, graph_execution_for_routing
    ):
        """Connected port whose routing_key is not in inputs dict should be skipped."""
        node_b = two_node_chain["node_b"]

        topology = GraphAnalyzer.analyze(graph_execution_for_routing.graph_version_id)

        node_execution_b = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_b,
            status=NodeExecutionStatus.RUNNING,
        )

        # Pass empty inputs — connected port "text" is missing
        result = store_node_inputs(
            node_id=node_b.id,
            node_execution=node_execution_b,
            topology=topology,
            inputs={},
        )

        assert result.all_valid is True
        assert len(result.routed_ports) == 0


def _conditional_templates():
    cond_tpl, _ = NodeTemplate.no_workspace_objects.get_or_create(
        name=CONDITIONAL_TEMPLATE_NAME,
        defaults={
            "display_name": "Conditional",
            "description": "",
            "categories": ["logic"],
            "input_definition": [],
            "output_definition": [],
            "input_mode": PortMode.DYNAMIC,
            "output_mode": PortMode.DYNAMIC,
            "config_schema": {},
        },
    )
    echo_tpl, _ = NodeTemplate.no_workspace_objects.get_or_create(
        name="echo",
        defaults={
            "display_name": "Echo",
            "description": "",
            "categories": ["testing"],
            "input_definition": [],
            "output_definition": [],
            "input_mode": PortMode.DYNAMIC,
            "output_mode": PortMode.DYNAMIC,
            "config_schema": {},
        },
    )
    return cond_tpl, echo_tpl


@pytest.mark.unit
class TestCollectBranchInputs:
    """Tests for dead-branch input handling in collect_node_inputs()."""

    def test_dead_input_gets_empty_string(
        self, db, active_graph_version, graph_execution_for_routing
    ):
        cond_tpl, echo_tpl = _conditional_templates()
        cond = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=cond_tpl,
            type=NodeType.ATOMIC,
            name="Cond",
            config={},
            position={"x": 0, "y": 0},
        )
        if_port = Port.no_workspace_objects.create(
            node=cond,
            key="custom",
            display_name="if",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        else_port = Port.no_workspace_objects.create(
            node=cond,
            key="custom",
            display_name="else",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        merge = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=echo_tpl,
            type=NodeType.ATOMIC,
            name="Merge",
            config={},
            position={"x": 200, "y": 0},
        )
        p1 = Port.no_workspace_objects.create(
            node=merge,
            key="custom",
            display_name="p1",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        p2 = Port.no_workspace_objects.create(
            node=merge,
            key="custom",
            display_name="p2",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version, source_node=cond, target_node=merge
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=if_port, target_port=p1
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=else_port, target_port=p2
        )

        cond_exec = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=cond,
            status=NodeExecutionStatus.SUCCESS,
        )
        ExecutionData.no_workspace_objects.create(
            node_execution=cond_exec, port=if_port, payload={"x": 1}
        )

        topology = GraphAnalyzer.analyze(active_graph_version.id)
        inputs = collect_node_inputs(merge.id, graph_execution_for_routing.id, topology)
        assert inputs == {"p1": {"x": 1}, "p2": BRANCH_NOT_TAKEN_VALUE}

    def test_dead_input_gets_default(
        self, db, active_graph_version, graph_execution_for_routing
    ):
        cond_tpl, echo_tpl = _conditional_templates()
        cond = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=cond_tpl,
            type=NodeType.ATOMIC,
            name="Cond",
            config={},
            position={"x": 0, "y": 0},
        )
        if_port = Port.no_workspace_objects.create(
            node=cond,
            key="custom",
            display_name="if",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        else_port = Port.no_workspace_objects.create(
            node=cond,
            key="custom",
            display_name="else",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        merge = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=echo_tpl,
            type=NodeType.ATOMIC,
            name="Merge",
            config={},
            position={"x": 200, "y": 0},
        )
        p1 = Port.no_workspace_objects.create(
            node=merge,
            key="custom",
            display_name="p1",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        p2 = Port.no_workspace_objects.create(
            node=merge,
            key="custom",
            display_name="p2",
            direction=PortDirection.INPUT,
            data_schema={},
            default_value="fallback",
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version, source_node=cond, target_node=merge
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=if_port, target_port=p1
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=else_port, target_port=p2
        )

        cond_exec = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=cond,
            status=NodeExecutionStatus.SUCCESS,
        )
        ExecutionData.no_workspace_objects.create(
            node_execution=cond_exec, port=if_port, payload={"x": 1}
        )

        topology = GraphAnalyzer.analyze(active_graph_version.id)
        inputs = collect_node_inputs(merge.id, graph_execution_for_routing.id, topology)
        assert inputs == {"p1": {"x": 1}, "p2": "fallback"}

    def test_transitive_dead_input(
        self, db, active_graph_version, graph_execution_for_routing
    ):
        cond_tpl, echo_tpl = _conditional_templates()
        cond = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=cond_tpl,
            type=NodeType.ATOMIC,
            name="Cond",
            config={},
            position={"x": 0, "y": 0},
        )
        if_port = Port.no_workspace_objects.create(
            node=cond,
            key="custom",
            display_name="if",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        else_port = Port.no_workspace_objects.create(
            node=cond,
            key="custom",
            display_name="else",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        node_b = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=echo_tpl,
            type=NodeType.ATOMIC,
            name="B",
            config={},
            position={"x": 100, "y": 0},
        )
        b_in = Port.no_workspace_objects.create(
            node=node_b,
            key="custom",
            display_name="in",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        b_out = Port.no_workspace_objects.create(
            node=node_b,
            key="custom",
            display_name="out",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        merge = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=echo_tpl,
            type=NodeType.ATOMIC,
            name="Merge",
            config={},
            position={"x": 200, "y": 0},
        )
        p1 = Port.no_workspace_objects.create(
            node=merge,
            key="custom",
            display_name="p1",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        p2 = Port.no_workspace_objects.create(
            node=merge,
            key="custom",
            display_name="p2",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version, source_node=cond, target_node=node_b
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version, source_node=cond, target_node=merge
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version, source_node=node_b, target_node=merge
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=if_port, target_port=p1
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=else_port, target_port=b_in
        )
        Edge.no_workspace_objects.create(
            graph_version=active_graph_version, source_port=b_out, target_port=p2
        )

        cond_exec = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=cond,
            status=NodeExecutionStatus.SUCCESS,
        )
        ExecutionData.no_workspace_objects.create(
            node_execution=cond_exec, port=if_port, payload={"x": 1}
        )
        NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_b,
            status=NodeExecutionStatus.SKIPPED,
            error_message=BRANCH_NOT_TAKEN_REASON,
        )

        topology = GraphAnalyzer.analyze(active_graph_version.id)
        inputs = collect_node_inputs(merge.id, graph_execution_for_routing.id, topology)
        assert inputs == {"p1": {"x": 1}, "p2": BRANCH_NOT_TAKEN_VALUE}

    def test_non_conditional_missing_still_omitted(
        self, db, two_node_chain, graph_execution_for_routing
    ):
        node_a = two_node_chain["node_a"]
        node_b = two_node_chain["node_b"]
        NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution_for_routing,
            node=node_a,
            status=NodeExecutionStatus.SUCCESS,
        )

        topology = GraphAnalyzer.analyze(graph_execution_for_routing.graph_version_id)
        inputs = collect_node_inputs(
            node_b.id, graph_execution_for_routing.id, topology
        )
        assert inputs == {}
