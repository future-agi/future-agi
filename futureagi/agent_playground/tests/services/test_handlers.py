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


class TestBaseHandler:
    """Tests for the NodePortHandler ABC contract."""

    def test_cannot_instantiate_abstract_class(self):
        with pytest.raises(TypeError):
            NodePortHandler()

    def test_concrete_handler_must_implement_handle(self):
        """A handler without handle() cannot be instantiated."""

        with pytest.raises(TypeError):

            class IncompleteHandler(NodePortHandler):
                pass

            IncompleteHandler()


class TestDefaultHandler:
    """Tests for DefaultHandler fallback logic."""

    def test_is_not_registered_in_registry(self):
        """DefaultHandler should not appear in the registry — it's used as explicit fallback."""
        for handler in _TEMPLATE_HANDLERS.values():
            assert not isinstance(handler, DefaultHandler)
        for handler in _TYPE_HANDLERS.values():
            assert not isinstance(handler, DefaultHandler)

    def test_implements_handle(self):
        handler = DefaultHandler()
        assert callable(handler.handle)


class TestLLMPromptHandler:
    """Tests for LLMPromptHandler structure."""

    def test_implements_handle(self):
        handler = LLMPromptHandler()
        assert callable(handler.handle)

    def test_is_registered_by_template_name(self):
        assert "llm_prompt" in _TEMPLATE_HANDLERS
        assert isinstance(_TEMPLATE_HANDLERS["llm_prompt"], LLMPromptHandler)


class TestSubgraphHandler:
    """Tests for SubgraphHandler structure."""

    def test_implements_handle(self):
        handler = SubgraphHandler()
        assert callable(handler.handle)

    def test_is_registered_by_node_type(self):
        assert NodeType.SUBGRAPH in _TYPE_HANDLERS
        assert isinstance(_TYPE_HANDLERS[NodeType.SUBGRAPH], SubgraphHandler)


@pytest.mark.django_db
class TestLLMHandlerIntegration:
    """Integration tests: LLMPromptHandler via create_node_with_ports."""

    def test_creates_ptn_and_ports_from_prompt(
        self, graph_version, llm_node_template, user, organization, workspace
    ):
        """LLM node creates PromptTemplateNode + input ports from variables + default output port."""
        from agent_playground.models.port import Port
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "LLM Test",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Hello {{name}}, tell me about {{topic}}",
                                }
                            ],
                        }
                    ],
                    "response_format": "text",
                },
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        # PromptTemplateNode was created
        assert PromptTemplateNode.no_workspace_objects.filter(node=node).exists()

        # Input ports from variables
        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        )
        assert input_ports.count() == 2
        names = {p.display_name for p in input_ports}
        assert names == {"name", "topic"}

        # Default output port
        output_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.OUTPUT
        )
        assert output_ports.count() == 1
        assert output_ports.first().display_name == "response"

    def test_llm_handler_uses_fe_output_ports_and_drops_fe_input_ports(
        self, graph_version, llm_node_template, user, organization, workspace
    ):
        """LLMPromptHandler uses FE-supplied output ports and ignores FE-supplied input ports."""
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        fe_output_id = str(uuid.uuid4())
        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "LLM Custom Output",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hi {{user_name}}"}],
                        }
                    ],
                    "response_format": "text",
                },
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "stale_fe_input",
                        "direction": PortDirection.INPUT,
                        "data_schema": {"type": "string"},
                    },
                    {
                        "id": fe_output_id,
                        "key": "response",
                        "display_name": "custom_output",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "string"},
                        "required": False,
                    },
                ],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        input_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).values_list("display_name", flat=True)
        )
        assert input_names == {"user_name"}

        output_ports = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.OUTPUT)
        )
        assert len(output_ports) == 1
        assert str(output_ports[0].id) == fe_output_id
        assert output_ports[0].display_name == "custom_output"
        assert output_ports[0].required is False

    def test_llm_node_without_prompt_creates_default_output_only(
        self, graph_version, llm_node_template, user, organization, workspace
    ):
        """LLM node without prompt_template still creates PTN and default output port."""
        from agent_playground.models.port import Port
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "LLM No Prompt",
                "node_template_id": str(llm_node_template.id),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        assert PromptTemplateNode.no_workspace_objects.filter(node=node).exists()
        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        )
        assert input_ports.count() == 0  # no prompt → no input ports

        output_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.OUTPUT
        )
        assert output_ports.count() == 1
        assert output_ports.first().display_name == "response"


@pytest.mark.django_db
class TestSubgraphHandlerIntegration:
    """Integration tests: SubgraphHandler via create_node_with_ports."""

    def test_creates_subgraph_node_with_input_mappings(
        self,
        graph_version,
        active_referenced_graph_version,
        user,
        organization,
        workspace,
    ):
        """Subgraph node creates input ports from explicit input_mappings."""
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "Sub Test",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "input_mappings": [
                    {"key": "context", "value": None},
                    {"key": "query", "value": None},
                ],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        )
        assert input_ports.count() == 2
        names = {p.display_name for p in input_ports}
        assert names == {"context", "query"}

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


@pytest.mark.django_db
class TestDefaultHandlerIntegration:
    """Integration tests: DefaultHandler via create_node_with_ports."""

    def test_strict_template_auto_creates_ports(
        self, graph_version, node_template, user, organization, workspace
    ):
        """Node with STRICT template gets ports auto-created from template definitions."""
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Strict Test",
                "node_template_id": str(node_template.id),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        ports = Port.no_workspace_objects.filter(node=node)
        assert ports.count() > 0
