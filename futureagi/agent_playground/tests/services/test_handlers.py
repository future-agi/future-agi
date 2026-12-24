"""Unit and integration tests for the handler registry and handler classes."""

import uuid

import pytest
from django.core.exceptions import ValidationError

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


class TestHandlerContract:
    """Hooks NodePortHandler gives every handler."""

    def test_handle_update_is_not_abstract(self):
        """A subclass with only handle() instantiates and inherits handle_update()."""

        class MinimalHandler(NodePortHandler):
            def handle(self, node, data, user, org, workspace, skip_validation=True):
                pass

        handler = MinimalHandler()
        assert callable(handler.handle_update)
        assert NodePortHandler.accepts_prompt_template is False

    @pytest.mark.parametrize(
        ("handler_cls", "expected"),
        [(DefaultHandler, False), (LLMPromptHandler, True), (SubgraphHandler, False)],
    )
    def test_accepts_prompt_template(self, handler_cls, expected):
        assert handler_cls.accepts_prompt_template is expected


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


@pytest.mark.django_db
class TestDefaultHandlerIntegration:
    """Integration tests: DefaultHandler via create_node_with_ports."""

    def test_strict_fe_output_merges_and_keeps_template_input(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        port_id = uuid.uuid4()
        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Strict Merge",
                "node_template_id": str(node_template.id),
                "ports": [
                    {
                        "id": port_id,
                        "key": "output1",
                        "display_name": "Result",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "boolean"},
                    }
                ],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        ports = list(Port.no_workspace_objects.filter(node=node))
        assert len(ports) == 2
        in_port = next(p for p in ports if p.direction == PortDirection.INPUT)
        out_port = next(p for p in ports if p.direction == PortDirection.OUTPUT)
        assert in_port.key == "input1"
        assert in_port.display_name == "input1"
        assert out_port.id == port_id
        assert out_port.display_name == "Result"
        assert out_port.data_schema == {"type": "string"}

    def test_strict_rejects_custom_fe_port(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.services.node_crud import create_node_with_ports

        with pytest.raises(ValidationError, match="strict-mode output"):
            create_node_with_ports(
                version=graph_version,
                data={
                    "id": str(uuid.uuid4()),
                    "type": NodeType.ATOMIC,
                    "name": "Strict Custom",
                    "node_template_id": str(node_template.id),
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "custom",
                            "display_name": "extra",
                            "direction": PortDirection.OUTPUT,
                        }
                    ],
                },
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_extensible_adds_custom_fe_port(
        self, graph_version, extensible_node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Extensible Custom",
                "node_template_id": str(extensible_node_template.id),
                "ports": [
                    {
                        "id": uuid.uuid4(),
                        "key": "custom",
                        "display_name": "extra",
                        "direction": PortDirection.OUTPUT,
                    }
                ],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        display_names = set(
            Port.no_workspace_objects.filter(node=node).values_list(
                "display_name", flat=True
            )
        )
        assert display_names == {"required_input", "required_output", "extra"}

    def test_dynamic_uses_only_fe_custom_ports(
        self, graph_version, dynamic_node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import create_node_with_ports

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Dynamic Custom",
                "node_template_id": str(dynamic_node_template.id),
                "ports": [
                    {
                        "id": uuid.uuid4(),
                        "key": "custom",
                        "display_name": "x",
                        "direction": PortDirection.INPUT,
                    }
                ],
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        ports = list(Port.no_workspace_objects.filter(node=node))
        assert len(ports) == 1
        assert ports[0].display_name == "x"

    def test_dynamic_rejects_non_custom_key(
        self, graph_version, dynamic_node_template, user, organization, workspace
    ):
        from agent_playground.services.node_crud import create_node_with_ports

        with pytest.raises(ValidationError, match="dynamic-mode"):
            create_node_with_ports(
                version=graph_version,
                data={
                    "id": str(uuid.uuid4()),
                    "type": NodeType.ATOMIC,
                    "name": "Dynamic Bad Key",
                    "node_template_id": str(dynamic_node_template.id),
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "foo",
                            "display_name": "foo",
                            "direction": PortDirection.INPUT,
                        }
                    ],
                },
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_ref_port_id_on_atomic_fe_port(
        self, graph_version, node_template, output_port, user, organization, workspace
    ):
        from agent_playground.services.node_crud import create_node_with_ports

        with pytest.raises(
            ValidationError, match="only allowed on ports of subgraph nodes"
        ):
            create_node_with_ports(
                version=graph_version,
                data={
                    "id": str(uuid.uuid4()),
                    "type": NodeType.ATOMIC,
                    "name": "Atomic Ref Port",
                    "node_template_id": str(node_template.id),
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "output1",
                            "display_name": "output1",
                            "direction": PortDirection.OUTPUT,
                            "ref_port_id": output_port.id,
                        }
                    ],
                },
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_duplicate_template_key(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.services.node_crud import create_node_with_ports

        with pytest.raises(ValidationError, match="Duplicate port key"):
            create_node_with_ports(
                version=graph_version,
                data={
                    "id": str(uuid.uuid4()),
                    "type": NodeType.ATOMIC,
                    "name": "Dup Key",
                    "node_template_id": str(node_template.id),
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "output1",
                            "display_name": "out_a",
                            "direction": PortDirection.OUTPUT,
                        },
                        {
                            "id": uuid.uuid4(),
                            "key": "output1",
                            "display_name": "out_b",
                            "direction": PortDirection.OUTPUT,
                        },
                    ],
                },
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_duplicate_display_name(
        self, graph_version, extensible_node_template, user, organization, workspace
    ):
        from agent_playground.services.node_crud import create_node_with_ports

        with pytest.raises(ValidationError, match="Duplicate port display name"):
            create_node_with_ports(
                version=graph_version,
                data={
                    "id": str(uuid.uuid4()),
                    "type": NodeType.ATOMIC,
                    "name": "Dup Display Name",
                    "node_template_id": str(extensible_node_template.id),
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "custom",
                            "display_name": "required_input",
                            "direction": PortDirection.INPUT,
                        }
                    ],
                },
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_duplicate_display_name_without_template(
        self, graph_version, user, organization, workspace
    ):
        from agent_playground.services.node_crud import create_node_with_ports

        ports = [
            {
                "id": uuid.uuid4(),
                "key": "custom",
                "display_name": "same",
                "direction": direction,
            }
            for direction in (PortDirection.INPUT, PortDirection.OUTPUT)
        ]
        with pytest.raises(ValidationError, match="Duplicate port display name"):
            create_node_with_ports(
                version=graph_version,
                data={
                    "id": str(uuid.uuid4()),
                    "type": NodeType.ATOMIC,
                    "name": "Draft No Template",
                    "ports": ports,
                },
                user=user,
                organization=organization,
                workspace=workspace,
            )


@pytest.mark.django_db
class TestHandleUpdateIntegration:
    """Integration tests: handler.handle_update via node_crud.update_node."""

    def test_default_patch_keeps_template_key_and_schema(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import (
            create_node_with_ports,
            update_node,
        )

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Default Patch",
                "node_template_id": str(node_template.id),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )
        orig_input = Port.no_workspace_objects.get(
            node=node, direction=PortDirection.INPUT
        )

        new_out_id = uuid.uuid4()
        update_node(
            node,
            {
                "ports": [
                    {
                        "id": new_out_id,
                        "key": "output1",
                        "display_name": "Renamed",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "boolean"},
                    }
                ]
            },
            user,
            organization,
            workspace,
        )

        active_outputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.OUTPUT)
        )
        assert len(active_outputs) == 1
        assert active_outputs[0].id == new_out_id
        assert active_outputs[0].key == "output1"
        assert active_outputs[0].display_name == "Renamed"
        assert active_outputs[0].data_schema == {"type": "string"}

        active_inputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.INPUT)
        )
        assert len(active_inputs) == 1
        assert active_inputs[0].id == orig_input.id

    def test_default_patch_empty_ports_recreates_template_output(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import (
            create_node_with_ports,
            update_node,
        )

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Default Empty Patch",
                "node_template_id": str(node_template.id),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )
        old_output = Port.no_workspace_objects.get(
            node=node, direction=PortDirection.OUTPUT
        )

        update_node(node, {"ports": []}, user, organization, workspace)

        active_outputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.OUTPUT)
        )
        assert len(active_outputs) == 1
        assert active_outputs[0].key == "output1"
        assert active_outputs[0].display_name == "output1"
        assert active_outputs[0].id != old_output.id

    def test_default_patch_custom_output_rejected_and_outputs_kept(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import (
            create_node_with_ports,
            update_node,
        )

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Default Reject Patch",
                "node_template_id": str(node_template.id),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )
        old_output = Port.no_workspace_objects.get(
            node=node, direction=PortDirection.OUTPUT
        )

        with pytest.raises(ValidationError, match="strict-mode output"):
            update_node(
                node,
                {
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "custom",
                            "display_name": "bad",
                            "direction": PortDirection.OUTPUT,
                        }
                    ]
                },
                user,
                organization,
                workspace,
            )

        old_output.refresh_from_db()
        assert old_output.deleted is False

    def test_default_patch_drops_input_ports_from_payload(
        self, graph_version, node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import (
            create_node_with_ports,
            update_node,
        )

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Default Drop Inputs",
                "node_template_id": str(node_template.id),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        update_node(
            node,
            {
                "ports": [
                    {
                        "id": uuid.uuid4(),
                        "key": "input1",
                        "display_name": "X",
                        "direction": PortDirection.INPUT,
                    },
                    {
                        "id": uuid.uuid4(),
                        "key": "output1",
                        "display_name": "output1",
                        "direction": PortDirection.OUTPUT,
                    },
                ]
            },
            user,
            organization,
            workspace,
        )

        active_inputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.INPUT)
        )
        assert len(active_inputs) == 1
        assert active_inputs[0].display_name == "input1"

        active_outputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.OUTPUT)
        )
        assert len(active_outputs) == 1

    def test_llm_patch_ports_replaces_outputs_verbatim(
        self, graph_version, llm_node_template, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import (
            create_node_with_ports,
            update_node,
        )

        node = create_node_with_ports(
            version=graph_version,
            data={
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "LLM Patch Ports",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "{{q}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        update_node(
            node,
            {
                "ports": [
                    {
                        "id": uuid.uuid4(),
                        "key": "custom",
                        "display_name": "answer",
                        "direction": PortDirection.OUTPUT,
                    }
                ]
            },
            user,
            organization,
            workspace,
        )

        active_outputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.OUTPUT)
        )
        assert len(active_outputs) == 1
        assert active_outputs[0].key == "custom"
        assert active_outputs[0].display_name == "answer"

        active_inputs = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.INPUT)
        )
        assert [p.display_name for p in active_inputs] == ["q"]

    def test_subgraph_patch_ports_replaces_outputs_verbatim(
        self, subgraph_node, user, organization, workspace
    ):
        from agent_playground.models.port import Port
        from agent_playground.services.node_crud import update_node

        update_node(
            subgraph_node,
            {
                "ports": [
                    {
                        "id": uuid.uuid4(),
                        "key": "custom",
                        "display_name": "out2",
                        "direction": PortDirection.OUTPUT,
                    }
                ]
            },
            user,
            organization,
            workspace,
        )

        active_output_names = set(
            Port.no_workspace_objects.filter(
                node=subgraph_node, direction=PortDirection.OUTPUT
            ).values_list("display_name", flat=True)
        )
        assert active_output_names == {"out2"}
