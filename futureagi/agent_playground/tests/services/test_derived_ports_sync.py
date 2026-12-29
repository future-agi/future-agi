"""Tests for the shared derived-port sync used by config-derived handlers."""

from typing import Any

import pytest

from agent_playground.models.choices import PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services.handlers.base import (
    DerivedPort,
    DerivedPorts,
    NodePortHandler,
    refresh_connected_edges,
    sync_derived_ports,
)


class _BranchHandler(NodePortHandler):
    """Test-only handler: one output per config branch, inputs from refs."""

    derives_ports = True

    def handle(self, node, data, user, organization, workspace, skip_validation=True):
        sync_derived_ports(node, self.derive_ports(node.config), skip_validation)

    def derive_ports(self, config: Any) -> DerivedPorts:
        return DerivedPorts(
            inputs=[DerivedPort(name=ref) for ref in config.get("refs", [])],
            outputs=[
                DerivedPort(
                    name=branch["id"],
                    metadata={"branch_label": branch["label"]},
                    data_schema={"type": "object"},
                )
                for branch in config.get("branches", [])
            ],
        )


def _live_ports(node: Node) -> dict[tuple[str, str], Port]:
    return {
        (p.direction, p.display_name): p
        for p in Port.no_workspace_objects.filter(node=node)
    }


def _sync(node: Node, config: dict[str, Any]) -> None:
    node.config = config
    sync_derived_ports(node, _BranchHandler().derive_ports(config), True)


@pytest.mark.unit
class TestDefaultHandlerApi:
    def test_default_derives_nothing_and_has_no_errors(self, node):
        from agent_playground.services.handlers import get_handler

        handler = get_handler(template_name=node.node_template.name)
        assert handler.derives_ports is False
        assert handler.derive_ports({"a": 1}) == DerivedPorts()
        assert handler.config_errors({"a": 1}, None, None) == []


@pytest.mark.unit
class TestSyncDerivedPorts:
    def test_creates_custom_ports_with_schema_and_metadata(self, dynamic_node):
        _sync(
            dynamic_node,
            {"branches": [{"id": "yes", "label": "Yes"}], "refs": ["Src.out"]},
        )

        ports = _live_ports(dynamic_node)
        assert set(ports) == {
            (PortDirection.OUTPUT, "yes"),
            (PortDirection.INPUT, "Src.out"),
        }
        out = ports[(PortDirection.OUTPUT, "yes")]
        assert out.key == "custom"
        assert out.metadata == {"branch_label": "Yes"}
        assert out.data_schema == {"type": "object"}
        inp = ports[(PortDirection.INPUT, "Src.out")]
        assert inp.key == "custom"
        assert inp.data_schema == {}
        assert inp.metadata == {}

    def test_a_derived_port_can_fill_a_template_port_key(self, dynamic_node):
        derived = DerivedPorts(
            outputs=[DerivedPort(name="result", key="result")],
            inputs=[DerivedPort(name="question")],
        )
        sync_derived_ports(dynamic_node, derived, True)

        ports = _live_ports(dynamic_node)
        assert ports[(PortDirection.OUTPUT, "result")].key == "result"
        assert ports[(PortDirection.INPUT, "question")].key == "custom"

    def test_kept_ports_keep_ids_and_metadata_updates(self, dynamic_node):
        _sync(dynamic_node, {"branches": [{"id": "yes", "label": "Yes"}]})
        before = _live_ports(dynamic_node)[(PortDirection.OUTPUT, "yes")]

        _sync(dynamic_node, {"branches": [{"id": "yes", "label": "Renamed"}]})

        after = _live_ports(dynamic_node)[(PortDirection.OUTPUT, "yes")]
        assert after.id == before.id
        assert after.metadata == {"branch_label": "Renamed"}

    def test_removed_ports_and_their_edges_are_soft_deleted(
        self, dynamic_node, graph_version, second_node
    ):
        _sync(
            dynamic_node,
            {
                "branches": [
                    {"id": "yes", "label": "Yes"},
                    {"id": "no", "label": "No"},
                ]
            },
        )
        no_port = _live_ports(dynamic_node)[(PortDirection.OUTPUT, "no")]
        target = Port(
            node=second_node,
            key="custom",
            display_name=f"{dynamic_node.name}.no",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        target.save(skip_validation=True)
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=dynamic_node,
            target_node=second_node,
        )
        edge = Edge.no_workspace_objects.create(
            graph_version=graph_version, source_port=no_port, target_port=target
        )

        _sync(dynamic_node, {"branches": [{"id": "yes", "label": "Yes"}]})

        assert set(_live_ports(dynamic_node)) == {(PortDirection.OUTPUT, "yes")}
        no_port = Port.all_objects.get(pk=no_port.pk)
        assert no_port.deleted
        assert Edge.all_objects.get(pk=edge.pk).deleted

    def test_same_name_other_direction_is_replaced(self, dynamic_node):
        _sync(dynamic_node, {"refs": ["x"]})
        _sync(dynamic_node, {"branches": [{"id": "x", "label": "X"}]})

        assert set(_live_ports(dynamic_node)) == {(PortDirection.OUTPUT, "x")}


@pytest.mark.unit
class TestRefreshConnectedEdges:
    def test_rematches_edges_into_downstream_nodes(
        self, dynamic_node, graph_version, second_node
    ):
        target = Port(
            node=second_node,
            key="custom",
            display_name=f"{dynamic_node.name}.yes",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        target.save(skip_validation=True)
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=dynamic_node,
            target_node=second_node,
        )
        _sync(dynamic_node, {"branches": [{"id": "yes", "label": "Yes"}]})
        assert not Edge.no_workspace_objects.filter(target_port=target).exists()

        refresh_connected_edges(dynamic_node)

        edge = Edge.no_workspace_objects.get(target_port=target)
        assert edge.source_port.display_name == "yes"
        assert edge.source_port.node_id == dynamic_node.id
