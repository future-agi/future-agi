from __future__ import annotations

from typing import Any

from django.utils import timezone

from agent_playground.models.choices import PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.node import Node
from agent_playground.models.port import Port
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.http_request_config import (
    HTTP_REQUEST_TEMPLATE_NAME,
    extract_http_variables,
    validate_http_request_config,
)
from agent_playground.services.node_crud import (
    _auto_create_edges_for_node,
    _create_ports_from_fe_array,
    _get_port_key_for_template,
)


def _new_input_port(node: Node, variable: str) -> Port:
    return Port(
        node=node,
        key="custom",  # dynamic input ports, as for prompt variables
        display_name=variable,
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )


def create_http_input_ports(
    node: Node, config: dict[str, Any], skip_validation: bool = True
) -> None:
    """Create one input port per {{variable}} in the node's config."""
    for variable in extract_http_variables(config):
        _new_input_port(node, variable).save(skip_validation=skip_validation)


def reconcile_http_input_ports(node: Node, config: dict[str, Any]) -> None:
    """
    Match the node's input ports to the {{variables}} in its config.

    Adds ports for new variables and soft-deletes the ports (and their edges)
    of variables that are gone, then wires new ports to existing connections.
    """
    now = timezone.now()
    wanted = extract_http_variables(config)
    existing = {
        port.display_name: port
        for port in Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        )
    }

    for variable in wanted:
        if variable not in existing:
            _new_input_port(node, variable).save(skip_validation=True)

    wanted_set = set(wanted)
    for name, port in existing.items():
        if name in wanted_set:
            continue
        Edge.no_workspace_objects.filter(source_port=port).update(
            deleted=True, deleted_at=now
        )
        Edge.no_workspace_objects.filter(target_port=port).update(
            deleted=True, deleted_at=now
        )
        port.deleted = True
        port.deleted_at = now
        port.save(skip_validation=True)

    _auto_create_edges_for_node(node)


class HttpRequestHandler(NodePortHandler):
    """Handler for http_request nodes.

    Checks the config against the template schema (types and bounds on a
    draft, the full schema otherwise), creates one input port per
    {{variable}} in the config, and output ports from FE data or the default
    'response' port. The runner always returns an object (status_code, headers,
    body), so an output port is stored as an object whatever type was sent: any
    other type would mark the answer invalid and skip the next node.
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
        config = node.config or {}
        validate_http_request_config(config, complete=not skip_validation)

        create_http_input_ports(node, config, skip_validation)

        output_ports = [
            {**p, "data_schema": {"type": "object"}}
            for p in data.get("ports", [])
            if p.get("direction") == PortDirection.OUTPUT
        ]
        if output_ports:
            _create_ports_from_fe_array(
                node,
                output_ports,
                organization=organization,
                workspace=workspace,
                skip_validation=skip_validation,
            )
        else:
            Port(
                node=node,
                key=_get_port_key_for_template(node, PortDirection.OUTPUT, "response"),
                display_name="response",
                direction=PortDirection.OUTPUT,
                data_schema={"type": "object"},
            ).save(skip_validation=skip_validation)

    def validate_draft_config(self, node: Node) -> None:
        # A new node has no URL yet: the http draft rule allows that.
        validate_http_request_config(node.config or {}, complete=False)

    def handle_update(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
    ) -> None:
        if "config" in data:
            reconcile_http_input_ports(node, node.config or {})
        super().handle_update(node, data, user, organization, workspace)


register_handler(HttpRequestHandler(), template_name=HTTP_REQUEST_TEMPLATE_NAME)
