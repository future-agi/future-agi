from tfc.temporal.agent_playground.types import GetReadyNodesOutput


def test_get_ready_nodes_output_default():
    output = GetReadyNodesOutput(
        ready_node_ids=[],
        skip_nodes=[],
        pending_node_ids=[],
        status="FAILED",
    )
    assert output.branch_skip_node_ids == []
