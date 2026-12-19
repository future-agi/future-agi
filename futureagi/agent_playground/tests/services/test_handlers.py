"""Unit and integration tests for the handler registry and handler classes."""

import uuid

import pytest

from agent_playground.models.choices import NodeType, PortDirection
from agent_playground.services.handlers._registry import (
    _TEMPLATE_HANDLERS,
    _TYPE_HANDLERS,
    get_handler,
    register_handler,
)
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.handlers.default import DefaultHandler
from agent_playground.services.handlers.llm_prompt import LLMPromptHandler
from agent_playground.services.handlers.subgraph import SubgraphHandler


class TestRegistry:
    """Tests for handler registry lookup and registration."""

    def test_get_handler_returns_llm_handler_for_llm_prompt(self):
        handler = get_handler(template_name="llm_prompt")
        assert isinstance(handler, LLMPromptHandler)

    def test_get_handler_returns_subgraph_handler_for_subgraph_type(self):
        handler = get_handler(node_type=NodeType.SUBGRAPH)
        assert isinstance(handler, SubgraphHandler)

    def test_get_handler_returns_default_for_unknown_template(self):
        handler = get_handler(template_name="nonexistent_template")
        assert isinstance(handler, DefaultHandler)

    def test_get_handler_returns_default_for_unknown_node_type(self):
        handler = get_handler(node_type="nonexistent_type")
        assert isinstance(handler, DefaultHandler)

    def test_get_handler_returns_default_when_no_args(self):
        handler = get_handler()
        assert isinstance(handler, DefaultHandler)

    def test_template_name_takes_priority_over_node_type(self):
        """When both template_name and node_type match, template_name wins."""
        handler = get_handler(template_name="llm_prompt", node_type=NodeType.SUBGRAPH)
        assert isinstance(handler, LLMPromptHandler)

    def test_falls_back_to_node_type_when_template_unknown(self):
        """When template_name doesn't match, fall back to node_type."""
        handler = get_handler(template_name="unknown", node_type=NodeType.SUBGRAPH)
        assert isinstance(handler, SubgraphHandler)

    def test_register_custom_handler(self):
        """Register a custom handler and look it up."""

        class DummyHandler(NodePortHandler):
            def handle(self, node, data, user, org, workspace, skip_validation=True):
                pass

        dummy = DummyHandler()
        register_handler(dummy, template_name="test_dummy")

        try:
            handler = get_handler(template_name="test_dummy")
            assert handler is dummy
        finally:
            _TEMPLATE_HANDLERS.pop("test_dummy", None)

    def test_register_handler_by_node_type(self):
        """Register a handler by node_type and look it up."""

        class DummyHandler(NodePortHandler):
            def handle(self, node, data, user, org, workspace, skip_validation=True):
                pass

        dummy = DummyHandler()
        register_handler(dummy, node_type="test_type")

        try:
            handler = get_handler(node_type="test_type")
            assert handler is dummy
        finally:
            _TYPE_HANDLERS.pop("test_type", None)


@pytest.mark.django_db
class TestSubgraphHandlerIntegration:
    """Integration tests: SubgraphHandler via create_node_with_ports."""

    def test_subgraph_with_stray_llm_template_id_does_not_route_to_llm_handler(
        self,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        user,
        organization,
        workspace,
    ):
        """SUBGRAPH node with a stray node_template_id must not resolve template or route to LLMPromptHandler."""
        from agent_playground.models.port import Port
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "Sub With Stray Template",
                "node_template_id": str(llm_node_template.id),
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "input_mappings": [{"key": "ctx", "value": None}],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        assert node.node_template is None
        assert not PromptTemplateNode.no_workspace_objects.filter(node=node).exists()
        input_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).values_list("display_name", flat=True)
        )
        assert input_names == {"ctx"}

    def test_subgraph_without_ref_graph_version_preserves_fe_ports(
        self, graph_version, user, organization, workspace
    ):
        """SUBGRAPH node with no ref_graph_version still creates FE-provided ports."""
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        port_id = str(uuid.uuid4())
        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "Unlinked Subgraph",
                "ports": [
                    {
                        "id": port_id,
                        "key": "custom",
                        "display_name": "out",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "string"},
                    }
                ],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        ports = list(Port.no_workspace_objects.filter(node=node))
        assert len(ports) == 1
        assert str(ports[0].id) == port_id
        assert ports[0].display_name == "out"
