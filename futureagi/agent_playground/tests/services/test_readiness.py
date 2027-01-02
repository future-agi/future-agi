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
    NodeExecutionStatus,
    NodeType,
    PortDirection,
    PortMode,
)
from agent_playground.models.node_connection import NodeConnection
from agent_playground.services.engine.analyzer import GraphAnalyzer
from agent_playground.services.engine.branching import (
    BRANCH_NOT_TAKEN_REASON,
    branch_dependencies,
)
from agent_playground.services.engine.readiness import (
    check_node_readiness,
    get_ready_and_skip_nodes,
)
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME


@pytest.mark.django_db
@pytest.mark.parametrize("has_output", [False, True], ids=["missing", "invalid"])
def test_unusable_connected_output(graph_version, edge, has_output):
    topology = GraphAnalyzer.analyze(graph_version.id)
    source = topology.ports[edge.source_port_id]
    target = topology.ports[edge.target_port_id]
    execution = GraphExecution.no_workspace_objects.create(graph_version=graph_version)
    producer = NodeExecution.no_workspace_objects.create(
        graph_execution=execution,
        node_id=source.node_id,
        status=NodeExecutionStatus.RUNNING,
    )

    def readiness():
        return check_node_readiness(target.node_id, topology, execution.id)

    # A still-running producer can supply the input, even if no row exists yet.
    waiting = readiness()
    assert not waiting.is_ready and not waiting.should_skip

    if has_output:
        # The source port requires a string.
        output = ExecutionData.no_workspace_objects.create(
            node_execution=producer, port=source, payload=42
        )
        assert not output.is_valid
    producer.status = NodeExecutionStatus.SUCCESS
    producer.save(update_fields=["status"])

    blocked = readiness()
    assert not blocked.is_ready
    assert blocked.should_skip
    (port,) = blocked.unsatisfied_ports
    assert port.port_id == target.id
    assert port.has_data is has_output

    # Even an empty string is a configured default, not a missing one.
    target.default_value = ""
    fallback = readiness()
    assert fallback.is_ready and not fallback.should_skip


def _graph(
    graph_version,
    node_specs,
    edge_specs,
    *,
    port_schemas=None,
    port_defaults=None,
    subgraph_versions=None,
):
    port_schemas = port_schemas or {}
    port_defaults = port_defaults or {}
    subgraph_versions = subgraph_versions or {}
    templates = {}
    for tpl_name in (CONDITIONAL_TEMPLATE_NAME, "echo"):
        templates[tpl_name], _ = NodeTemplate.no_workspace_objects.get_or_create(
            name=tpl_name,
            defaults={
                "display_name": tpl_name.title(),
                "description": "",
                "categories": [
                    "logic" if tpl_name == CONDITIONAL_TEMPLATE_NAME else "testing"
                ],
                "input_definition": [],
                "output_definition": [],
                "input_mode": PortMode.DYNAMIC,
                "output_mode": PortMode.DYNAMIC,
                "config_schema": {},
            },
        )

    nodes = {}
    ports = {}
    for name, (kind, inputs, outputs) in node_specs.items():
        if kind == "subgraph":
            node = Node.no_workspace_objects.create(
                graph_version=graph_version,
                node_template=None,
                ref_graph_version=subgraph_versions[name],
                type=NodeType.SUBGRAPH,
                name=name,
                config={},
                position={"x": 0, "y": 0},
            )
        else:
            node = Node.no_workspace_objects.create(
                graph_version=graph_version,
                node_template=templates[kind],
                type=NodeType.ATOMIC,
                name=name,
                config={},
                position={"x": 0, "y": 0},
            )
        nodes[name] = node
        for port_name in inputs:
            ports[(name, port_name)] = Port.no_workspace_objects.create(
                node=node,
                key="custom",
                display_name=port_name,
                direction=PortDirection.INPUT,
                data_schema=port_schemas.get((name, port_name), {}),
                default_value=port_defaults.get((name, port_name)),
            )
        for port_name in outputs:
            ports[(name, port_name)] = Port.no_workspace_objects.create(
                node=node,
                key="custom",
                display_name=port_name,
                direction=PortDirection.OUTPUT,
                data_schema=port_schemas.get((name, port_name), {}),
            )

    seen_conns = set()
    for src_name, _, dst_name, _ in edge_specs:
        pair = (src_name, dst_name)
        if pair not in seen_conns:
            seen_conns.add(pair)
            NodeConnection.no_workspace_objects.create(
                graph_version=graph_version,
                source_node=nodes[src_name],
                target_node=nodes[dst_name],
            )
    for src_name, src_port, dst_name, dst_port in edge_specs:
        Edge.no_workspace_objects.create(
            graph_version=graph_version,
            source_port=ports[(src_name, src_port)],
            target_port=ports[(dst_name, dst_port)],
        )

    topology = GraphAnalyzer.analyze(graph_version.id)
    execution = GraphExecution.no_workspace_objects.create(graph_version=graph_version)
    return topology, execution, nodes, ports


def _finish(
    execution,
    node,
    *,
    status=NodeExecutionStatus.SUCCESS,
    error_message=None,
    outputs=None,
):
    node_exec = NodeExecution.no_workspace_objects.create(
        graph_execution=execution,
        node=node,
        status=status,
        error_message=error_message,
    )
    for port, payload in (outputs or {}).items():
        ExecutionData.no_workspace_objects.create(
            node_execution=node_exec,
            port=port,
            payload=payload,
        )
    return node_exec


@pytest.mark.django_db
def test_untaken_branch_skips(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], []),
            "B": ("echo", ["in"], []),
        },
        [("Cond", "if", "A", "in"), ("Cond", "else", "B", "in")],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {"ok": True}})

    result = check_node_readiness(nodes["B"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason == BRANCH_NOT_TAKEN_REASON
    assert len(result.unsatisfied_ports) == 1
    assert result.unsatisfied_ports[0].reason == BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_taken_branch_ready(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], []),
        },
        [("Cond", "if", "A", "in")],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {"ok": True}})

    result = check_node_readiness(nodes["A"].id, topology, execution.id)
    assert result.is_ready
    assert not result.should_skip
    assert result.skip_reason is None
    assert result.unsatisfied_ports == []


@pytest.mark.django_db
def test_conditional_invalid_data_fails(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], []),
        },
        [("Cond", "if", "A", "in")],
        port_schemas={("Cond", "if"): {"type": "string"}},
    )
    node_exec = _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: 42})
    ed = ExecutionData.no_workspace_objects.get(
        node_execution=node_exec, port=ports[("Cond", "if")]
    )
    assert not ed.is_valid

    result = check_node_readiness(nodes["A"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason is not None
    assert "produced invalid data" in result.skip_reason


@pytest.mark.django_db
def test_transitive_branch_skip(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "B": ("echo", ["in"], ["out"]),
            "C": ("echo", ["in"], []),
        },
        [("Cond", "else", "B", "in"), ("B", "out", "C", "in")],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {}})
    _finish(
        execution,
        nodes["B"],
        status=NodeExecutionStatus.SKIPPED,
        error_message=BRANCH_NOT_TAKEN_REASON,
    )

    result = check_node_readiness(nodes["C"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason == BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_other_skip_reason_unchanged(graph_version):
    topology, execution, nodes, _ = _graph(
        graph_version,
        {
            "B": ("echo", [], ["out"]),
            "C": ("echo", ["in"], []),
        },
        [("B", "out", "C", "in")],
    )
    _finish(
        execution,
        nodes["B"],
        status=NodeExecutionStatus.SKIPPED,
        error_message="x",
    )

    result = check_node_readiness(nodes["C"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason == (
        f"Upstream node {nodes['B'].id} is skipped, port 'in' has no default value"
    )


@pytest.mark.django_db
def test_dead_plus_pending_waits(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], ["out"]),
            "B": ("echo", ["in"], ["out"]),
            "M": ("echo", ["p1", "p2"], []),
        },
        [
            ("Cond", "if", "A", "in"),
            ("Cond", "else", "B", "in"),
            ("A", "out", "M", "p1"),
            ("B", "out", "M", "p2"),
        ],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {}})
    _finish(
        execution,
        nodes["B"],
        status=NodeExecutionStatus.SKIPPED,
        error_message=BRANCH_NOT_TAKEN_REASON,
    )
    _finish(execution, nodes["A"], status=NodeExecutionStatus.RUNNING)

    result = check_node_readiness(nodes["M"].id, topology, execution.id)
    assert not result.is_ready
    assert not result.should_skip


@pytest.mark.django_db
def test_merge_same_conditional_ready(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], ["out"]),
            "B": ("echo", ["in"], ["out"]),
            "M": ("echo", ["p1", "p2"], []),
        },
        [
            ("Cond", "if", "A", "in"),
            ("Cond", "else", "B", "in"),
            ("A", "out", "M", "p1"),
            ("B", "out", "M", "p2"),
        ],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "else")]: {}})
    _finish(
        execution,
        nodes["A"],
        status=NodeExecutionStatus.SKIPPED,
        error_message=BRANCH_NOT_TAKEN_REASON,
    )
    _finish(execution, nodes["B"], outputs={ports[("B", "out")]: "from-b"})

    result = check_node_readiness(nodes["M"].id, topology, execution.id)
    assert result.is_ready
    assert not result.should_skip
    assert result.skip_reason is None
    assert result.unsatisfied_ports == []


@pytest.mark.django_db
def test_dead_plus_live_non_branch_skips(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "In": ("echo", [], ["out"]),
            "Cond": (CONDITIONAL_TEMPLATE_NAME, ["in"], ["if", "else"]),
            "X": ("echo", ["live", "dead"], []),
        },
        [
            ("In", "out", "Cond", "in"),
            ("In", "out", "X", "live"),
            ("Cond", "else", "X", "dead"),
        ],
    )
    _finish(execution, nodes["In"], outputs={ports[("In", "out")]: "val"})
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {}})

    result = check_node_readiness(nodes["X"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason == BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_live_input_under_other_conditional_does_not_revive(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond1": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], ["output1"]),
            "Cond2": (CONDITIONAL_TEMPLATE_NAME, ["in"], ["if", "else"]),
            "X": ("echo", ["from_c2", "from_a"], []),
        },
        [
            ("Cond1", "if", "A", "in"),
            ("A", "output1", "Cond2", "in"),
            ("Cond2", "if", "X", "from_c2"),
            ("A", "output1", "X", "from_a"),
        ],
    )
    _finish(execution, nodes["Cond1"], outputs={ports[("Cond1", "if")]: {}})
    _finish(execution, nodes["A"], outputs={ports[("A", "output1")]: "a-val"})
    _finish(execution, nodes["Cond2"], outputs={ports[("Cond2", "else")]: {}})

    result = check_node_readiness(nodes["X"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason == BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_unrelated_conditionals_and(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "C1": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "C2": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], ["out"]),
            "Y": ("echo", ["in"], ["out"]),
            "M": ("echo", ["p1", "p2"], []),
        },
        [
            ("C1", "if", "A", "in"),
            ("A", "out", "M", "p1"),
            ("C2", "if", "Y", "in"),
            ("Y", "out", "M", "p2"),
        ],
    )
    _finish(execution, nodes["C1"], outputs={ports[("C1", "else")]: {}})
    _finish(
        execution,
        nodes["A"],
        status=NodeExecutionStatus.SKIPPED,
        error_message=BRANCH_NOT_TAKEN_REASON,
    )
    _finish(execution, nodes["C2"], outputs={ports[("C2", "if")]: {}})
    _finish(execution, nodes["Y"], outputs={ports[("Y", "out")]: "y-val"})

    result = check_node_readiness(nodes["M"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason == BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_post_merge_consumer_ready(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], ["out"]),
            "B": ("echo", ["in"], ["out"]),
            "M": ("echo", ["p1", "p2"], ["out"]),
            "Z": ("echo", ["from_if", "from_m"], []),
        },
        [
            ("Cond", "if", "A", "in"),
            ("Cond", "else", "B", "in"),
            ("A", "out", "M", "p1"),
            ("B", "out", "M", "p2"),
            ("Cond", "if", "Z", "from_if"),
            ("M", "out", "Z", "from_m"),
        ],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "else")]: {}})
    _finish(
        execution,
        nodes["A"],
        status=NodeExecutionStatus.SKIPPED,
        error_message=BRANCH_NOT_TAKEN_REASON,
    )
    _finish(execution, nodes["B"], outputs={ports[("B", "out")]: "b-val"})
    _finish(execution, nodes["M"], outputs={ports[("M", "out")]: "m-val"})

    result = check_node_readiness(nodes["Z"].id, topology, execution.id)
    assert result.is_ready
    assert not result.should_skip


@pytest.mark.django_db
def test_branch_dependencies_map(graph_version):
    topology, _, nodes, ports = _graph(
        graph_version,
        {
            "In": ("echo", [], ["out"]),
            "Cond1": (CONDITIONAL_TEMPLATE_NAME, ["in"], ["if", "else"]),
            "A": ("echo", ["in"], ["out"]),
            "B": ("echo", ["in"], ["out"]),
            "Cond2": (CONDITIONAL_TEMPLATE_NAME, ["in"], ["if", "else"]),
            "C": ("echo", ["in"], []),
            "M": ("echo", ["p1", "p2"], []),
        },
        [
            ("In", "out", "Cond1", "in"),
            ("Cond1", "if", "A", "in"),
            ("Cond1", "else", "B", "in"),
            ("A", "out", "Cond2", "in"),
            ("Cond2", "if", "C", "in"),
            ("A", "out", "M", "p1"),
            ("B", "out", "M", "p2"),
        ],
    )

    assert branch_dependencies(nodes["In"].id, topology) == {}
    assert branch_dependencies(nodes["Cond1"].id, topology) == {}
    assert branch_dependencies(nodes["A"].id, topology) == {
        nodes["Cond1"].id: {ports[("Cond1", "if")].id}
    }
    assert branch_dependencies(nodes["M"].id, topology) == {
        nodes["Cond1"].id: {
            ports[("Cond1", "if")].id,
            ports[("Cond1", "else")].id,
        }
    }
    assert branch_dependencies(nodes["C"].id, topology) == {
        nodes["Cond1"].id: {ports[("Cond1", "if")].id},
        nodes["Cond2"].id: {ports[("Cond2", "if")].id},
    }


@pytest.mark.django_db
def test_dead_plus_failed_is_failure(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "Bad": ("echo", [], ["out"]),
            "M": ("echo", ["dead", "bad"], []),
        },
        [
            ("Cond", "else", "M", "dead"),
            ("Bad", "out", "M", "bad"),
        ],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {}})
    _finish(
        execution,
        nodes["Bad"],
        status=NodeExecutionStatus.FAILED,
        error_message="boom",
    )

    result = check_node_readiness(nodes["M"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason != BRANCH_NOT_TAKEN_REASON
    assert "is failed" in (result.skip_reason or "")


@pytest.mark.django_db
def test_dead_with_default_still_skips(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "B": ("echo", ["in"], ["out"]),
            "C": ("echo", ["in"], []),
        },
        [("Cond", "else", "B", "in"), ("B", "out", "C", "in")],
        port_defaults={("B", "in"): "fallback", ("C", "in"): "fallback"},
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {}})

    direct = check_node_readiness(nodes["B"].id, topology, execution.id)
    assert not direct.is_ready
    assert direct.should_skip
    assert direct.skip_reason == BRANCH_NOT_TAKEN_REASON

    _finish(
        execution,
        nodes["B"],
        status=NodeExecutionStatus.SKIPPED,
        error_message=BRANCH_NOT_TAKEN_REASON,
    )
    transitive = check_node_readiness(nodes["C"].id, topology, execution.id)
    assert not transitive.is_ready
    assert transitive.should_skip
    assert transitive.skip_reason == BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_non_conditional_no_data_unchanged(graph_version):
    topology, execution, nodes, _ = _graph(
        graph_version,
        {
            "Src": ("echo", [], ["out"]),
            "Dst": ("echo", ["in"], []),
        },
        [("Src", "out", "Dst", "in")],
    )
    _finish(execution, nodes["Src"])

    result = check_node_readiness(nodes["Dst"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason is not None
    assert "produced no data" in result.skip_reason
    assert result.skip_reason != BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_subgraph_source_never_dead(graph_version, active_referenced_graph_version):
    topology, execution, nodes, _ = _graph(
        graph_version,
        {
            "Sub": ("subgraph", [], ["out"]),
            "Dst": ("echo", ["in"], []),
        },
        [("Sub", "out", "Dst", "in")],
        subgraph_versions={"Sub": active_referenced_graph_version},
    )
    assert nodes["Sub"].node_template is None
    _finish(execution, nodes["Sub"])

    result = check_node_readiness(nodes["Dst"].id, topology, execution.id)
    assert not result.is_ready
    assert result.should_skip
    assert result.skip_reason is not None
    assert "produced no data" in result.skip_reason
    assert result.skip_reason != BRANCH_NOT_TAKEN_REASON


@pytest.mark.django_db
def test_get_ready_and_skip_nodes_reason(graph_version):
    topology, execution, nodes, ports = _graph(
        graph_version,
        {
            "Cond": (CONDITIONAL_TEMPLATE_NAME, [], ["if", "else"]),
            "A": ("echo", ["in"], []),
            "B": ("echo", ["in"], []),
        },
        [("Cond", "if", "A", "in"), ("Cond", "else", "B", "in")],
    )
    _finish(execution, nodes["Cond"], outputs={ports[("Cond", "if")]: {"v": 1}})

    ready, skip, pending = get_ready_and_skip_nodes(topology, execution.id)
    assert ready == [nodes["A"].id]
    assert skip == [(nodes["B"].id, BRANCH_NOT_TAKEN_REASON)]
    assert pending == []


def test_branch_not_taken_reason_is_pinned():
    # Persisted value: mark_node_skipped writes it to NodeExecution.error_message and
    # readiness reads it back from rows, so rewording it breaks in-flight runs.
    assert BRANCH_NOT_TAKEN_REASON == "Branch not taken"
