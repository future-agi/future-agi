from __future__ import annotations

from typing import Any

from agent_playground.models.choices import NodeType
from agent_playground.models.node import Node
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.node_crud import (
    _create_ports_from_fe_array,
    _create_subgraph_input_ports,
    _create_subgraph_input_ports_from_mappings,
    _create_subgraph_output_ports,
    _validate_subgraph_fe_ports,
)


class SubgraphHandler(NodePortHandler):
    """Handler for subgraph nodes.

    Creates input ports from explicit input_mappings or exposed ports
    of the referenced graph version, and output ports from FE data
    or exposed output ports.
    """

    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        ref_graph_version = node.ref_graph_version
        ports_data = data.get("ports", [])
        if not ref_graph_version:
            if ports_data:
                _create_ports_from_fe_array(
                    node,
                    ports_data,
                    organization=organization,
                    workspace=workspace,
                    skip_validation=skip_validation,
                )
            return

        input_mappings = data.get("input_mappings", [])

        # Input ports
        if input_mappings:
            _create_subgraph_input_ports_from_mappings(
                node,
                input_mappings,
                ref_graph_version=ref_graph_version,
                skip_validation=skip_validation,
            )
        else:
            _create_subgraph_input_ports(node, ref_graph_version, skip_validation)

        # Output ports
        if ports_data:
            _validate_subgraph_fe_ports(ports_data, ref_graph_version)
            _create_ports_from_fe_array(
                node,
                ports_data,
                organization=organization,
                workspace=workspace,
                skip_validation=skip_validation,
            )
        else:
            _create_subgraph_output_ports(node, ref_graph_version, skip_validation)


register_handler(SubgraphHandler(), node_type=NodeType.SUBGRAPH)
