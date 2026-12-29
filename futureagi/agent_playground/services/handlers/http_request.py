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
    _merge_template_ports,
    _soft_delete_ports,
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


def _output_port_specs(
    node: Node, ports_data: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The template's output ports, named by the client and typed as an object.

    The runner always returns an object (status_code, headers, body). The
    template leaves the type open, so it is set here: the web builder accepts
    {{node.response.body}} only for a port typed as an object.
    """
    return [
        {**spec, "data_schema": {"type": "object"}}
        for spec in _merge_template_ports(node, ports_data, PortDirection.OUTPUT)
    ]


def _sync_output_schemas(node: Node) -> None:
    """Give stored output ports the runner's schema; ids and edges stay."""
    for spec in _output_port_specs(node, []):
        output_schema = spec["data_schema"]
        stored = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.OUTPUT, key=spec["key"]
        )
        stored.exclude(data_schema=output_schema).update(
            data_schema=output_schema, updated_at=timezone.now()
        )


def _update_output_port(
    node: Node, ports_data: list[dict[str, Any]], organization: Any, workspace: Any
) -> None:
    """Apply the client's output port to the stored one; its id and edges stay.

    A port is created only when the node has none. Without an output port in
    ``ports_data`` the stored name is kept.
    """
    (spec,) = _output_port_specs(node, ports_data)
    stored = list(
        Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.OUTPUT
        ).order_by("created_at")
    )
    if not stored:
        _create_ports_from_fe_array(node, [spec], organization, workspace)
        return

    Port(node=node, ref_port_id=spec.get("ref_port_id"))._validate_ref_port_allowed()
    # Older drafts may hold a port under another key, or more than one port.
    port = next((p for p in stored if p.key == spec["key"]), stored[0])
    _soft_delete_ports([other for other in stored if other.pk != port.pk])

    port.key = spec["key"]
    port.data_schema = spec["data_schema"]
    if any(pd.get("direction") == PortDirection.OUTPUT for pd in ports_data):
        port.display_name = spec["display_name"]
    port.save(
        skip_validation=True,
        update_fields=["key", "display_name", "data_schema", "updated_at"],
    )


class HttpRequestHandler(NodePortHandler):
    """Handler for http_request nodes.

    Checks the config against the template schema (types and bounds on a
    draft, the full schema otherwise) and creates one input port per
    {{variable}} in the config. Output ports are the template's: the client
    may name them, but they are stored as an object whatever type was sent,
    because the runner returns the same shape for every request and any other
    type would mark the answer invalid and skip the next node.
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

        _create_ports_from_fe_array(
            node,
            _output_port_specs(node, data.get("ports", [])),
            organization=organization,
            workspace=workspace,
            skip_validation=skip_validation,
        )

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
            _sync_output_schemas(node)
        if "ports" in data:
            _update_output_port(node, data["ports"], organization, workspace)


register_handler(HttpRequestHandler(), template_name=HTTP_REQUEST_TEMPLATE_NAME)
