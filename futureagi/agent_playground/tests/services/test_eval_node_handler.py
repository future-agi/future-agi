"""Tests for EvalHandler port lifecycle and graph activation checks."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.core.exceptions import ValidationError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agent_playground.models.choices import NodeType, PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.graph import Graph
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services import node_crud
from agent_playground.services.handlers import get_handler
from agent_playground.services.handlers.eval_node import EvalHandler
from agent_playground.tests.conftest import _make_eval_check_template, _spec
from agent_playground.utils.graph_validation import validate_version_for_activation
from model_hub.models.evals_metric import EvalTemplate


def _create_eval(
    graph_version: Any,
    user: Any,
    organization: Any,
    workspace: Any,
    eval_node_template: Any,
    config: Any,
    name: str = "Eval",
) -> Node:
    return node_crud.create_node(
        graph_version,
        {
            "id": uuid.uuid4(),
            "type": NodeType.ATOMIC,
            "name": name,
            "node_template_id": eval_node_template.id,
            "config": config,
        },
        user,
        organization,
        workspace,
    )[0]


def _ports(node: Node) -> set[tuple[str, str]]:
    return {
        (p.direction, p.display_name)
        for p in Port.no_workspace_objects.filter(node=node)
    }


@pytest.mark.django_db
class TestEvalHandlerCreate:
    def test_registry_returns_eval_handler(self):
        assert isinstance(get_handler(template_name="eval"), EvalHandler)

    def test_empty_config_has_only_passthrough(
        self, graph_version, user, organization, workspace, eval_node_template
    ):
        node = _create_eval(
            graph_version, user, organization, workspace, eval_node_template, {}
        )
        assert _ports(node) == {(PortDirection.OUTPUT, "passthrough")}

    def test_ports_derived_and_version_pinned(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template)]},
        )
        assert _ports(node) == {
            (PortDirection.OUTPUT, "quality"),
            (PortDirection.OUTPUT, "passthrough"),
            (PortDirection.INPUT, "question"),
            (PortDirection.INPUT, "LLM.response"),
        }
        ports = list(Port.no_workspace_objects.filter(node=node))
        assert all(p.key == "custom" for p in ports)
        for p in ports:
            if p.direction == PortDirection.OUTPUT:
                assert p.data_schema == {"type": "object"}
            else:
                assert p.data_schema == {}

        node.refresh_from_db()
        assert node.config["evaluators"][0]["version_number"] == 2

    def test_explicit_version_kept(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template, version_number=1)]},
        )
        node.refresh_from_db()
        assert node.config["evaluators"][0]["version_number"] == 1

    def test_unknown_version_rejected(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        with pytest.raises(ValidationError, match="version 99 not found"):
            _create_eval(
                graph_version,
                user,
                organization,
                workspace,
                eval_node_template,
                {"evaluators": [_spec(user_eval_template, version_number=99)]},
            )

    def test_client_ports_ignored(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        node, _ = node_crud.create_node(
            graph_version,
            {
                "id": uuid.uuid4(),
                "type": NodeType.ATOMIC,
                "name": "Eval",
                "node_template_id": eval_node_template.id,
                "config": {"evaluators": [_spec(user_eval_template)]},
                "ports": [
                    {
                        "key": "custom",
                        "display_name": "x",
                        "direction": PortDirection.OUTPUT,
                    }
                ],
            },
            user,
            organization,
            workspace,
        )
        assert (PortDirection.OUTPUT, "x") not in _ports(node)

    def test_foreign_template_rejected(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        foreign_eval_template,
    ):
        with pytest.raises(ValidationError, match="eval template not found"):
            _create_eval(
                graph_version,
                user,
                organization,
                workspace,
                eval_node_template,
                {"evaluators": [_spec(foreign_eval_template)]},
            )

    def test_system_template_left_unpinned(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        system_eval_template,
    ):
        node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(system_eval_template, mapping={"output": "answer"})]},
        )
        node.refresh_from_db()
        assert node.config["evaluators"][0].get("version_number") is None

    def test_non_object_config_rejected(
        self, graph_version, user, organization, workspace, eval_node_template
    ):
        with pytest.raises(ValidationError, match="config must be an object"):
            _create_eval(
                graph_version, user, organization, workspace, eval_node_template, [1]
            )

    def test_display_name_clash_rejected(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        with pytest.raises(ValidationError, match="clashes"):
            _create_eval(
                graph_version,
                user,
                organization,
                workspace,
                eval_node_template,
                {
                    "evaluators": [
                        _spec(user_eval_template, key="question"),
                        _spec(
                            user_eval_template,
                            key="other",
                            mapping={"input": "question", "output": "LLM.response"},
                        ),
                    ]
                },
            )

    def test_scope_comes_from_graph_not_arguments(
        self,
        graph_version,
        user,
        eval_node_template,
        user_eval_template,
    ):
        other_org = Organization.objects.create(name="Handler Scope Other Org")
        other_ws = Workspace.objects.create(
            name="Handler Scope Other WS",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_org_template = _make_eval_check_template(
            other_org, "ap-node-handler-other-org-check"
        )

        # Caller scope that does not own the graph is refused before the handler runs.
        with pytest.raises(Graph.DoesNotExist):
            node_crud.create_node(
                graph_version,
                {
                    "id": uuid.uuid4(),
                    "type": NodeType.ATOMIC,
                    "name": "EvalOtherOrg",
                    "node_template_id": eval_node_template.id,
                    "config": {"evaluators": [_spec(other_org_template)]},
                },
                user,
                other_org,
                other_ws,
            )

        graph = graph_version.graph
        node, _ = node_crud.create_node(
            graph_version,
            {
                "id": uuid.uuid4(),
                "type": NodeType.ATOMIC,
                "name": "EvalGraphOrg",
                "node_template_id": eval_node_template.id,
                "config": {"evaluators": [_spec(user_eval_template)]},
            },
            user,
            graph.organization,
            graph.workspace,
        )
        node.refresh_from_db()
        assert node.config["evaluators"][0]["version_number"] == 2

        with pytest.raises(ValidationError, match="eval template not found"):
            node_crud.update_node(
                node,
                {"config": {"evaluators": [_spec(other_org_template)]}},
                user,
                graph.organization,
                graph.workspace,
            )


@pytest.mark.django_db
class TestEvalHandlerUpdate:
    def test_patch_adds_evaluator_and_wires_downstream(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        dynamic_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template, key="quality")]},
        )
        down = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_node_template,
            type=NodeType.ATOMIC,
            name="Down",
            config={},
        )
        down_in = Port(
            node=down,
            key="custom",
            display_name="Eval.tone.output",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        down_in.save(skip_validation=True)
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=eval_node,
            target_node=down,
        )

        node_crud.update_node(
            eval_node,
            {
                "config": {
                    "evaluators": [
                        _spec(user_eval_template, key="quality"),
                        _spec(user_eval_template, key="tone"),
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        tone_port = Port.no_workspace_objects.get(
            node=eval_node,
            direction=PortDirection.OUTPUT,
            display_name="tone",
        )
        assert Edge.no_workspace_objects.filter(
            source_port=tone_port, target_port=down_in
        ).exists()

    def test_patch_keeps_ids_of_kept_ports(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template, key="quality")]},
        )
        quality_id = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.OUTPUT, display_name="quality"
        ).id
        passthrough_id = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.OUTPUT, display_name="passthrough"
        ).id
        old_in_id = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.INPUT, display_name="LLM.response"
        ).id

        node_crud.update_node(
            eval_node,
            {
                "config": {
                    "evaluators": [
                        _spec(
                            user_eval_template,
                            key="quality",
                            mapping={"input": "question", "output": "Other.out"},
                        )
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        assert (
            Port.no_workspace_objects.get(
                node=eval_node, direction=PortDirection.OUTPUT, display_name="quality"
            ).id
            == quality_id
        )
        assert (
            Port.no_workspace_objects.get(
                node=eval_node,
                direction=PortDirection.OUTPUT,
                display_name="passthrough",
            ).id
            == passthrough_id
        )
        assert (PortDirection.INPUT, "Other.out") in _ports(eval_node)
        assert Port.all_objects.get(id=old_in_id).deleted is True

    def test_patch_removing_evaluator_cascades(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        dynamic_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {
                "evaluators": [
                    _spec(user_eval_template, key="quality"),
                    _spec(user_eval_template, key="tone"),
                ]
            },
        )
        down = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_node_template,
            type=NodeType.ATOMIC,
            name="Down",
            config={},
        )
        down_in = Port(
            node=down,
            key="custom",
            display_name="Eval.tone.output",
            direction=PortDirection.INPUT,
            data_schema={},
        )
        down_in.save(skip_validation=True)
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=eval_node,
            target_node=down,
        )
        tone_port = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.OUTPUT, display_name="tone"
        )
        edge = Edge.no_workspace_objects.create(
            graph_version=graph_version, source_port=tone_port, target_port=down_in
        )

        node_crud.update_node(
            eval_node,
            {"config": {"evaluators": [_spec(user_eval_template, key="quality")]}},
            user,
            organization,
            workspace,
        )

        assert Port.all_objects.get(id=tone_port.id).deleted is True
        assert Edge.all_objects.get(id=edge.id).deleted is True

    def test_patch_ports_refused(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template)]},
        )
        with pytest.raises(ValidationError, match="derived from its config"):
            node_crud.update_node(
                eval_node, {"ports": []}, user, organization, workspace
            )

    def test_patch_name_only_keeps_ports(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template)]},
        )
        before = _ports(eval_node)
        node_crud.update_node(
            eval_node, {"name": "Eval2"}, user, organization, workspace
        )
        assert _ports(eval_node) == before

    def test_patch_without_version_repins_to_default(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template, version_number=1)]},
        )
        assert eval_node.config["evaluators"][0]["version_number"] == 1

        node_crud.update_node(
            eval_node,
            {"config": {"evaluators": [_spec(user_eval_template)]}},
            user,
            organization,
            workspace,
        )
        eval_node.refresh_from_db()
        assert eval_node.config["evaluators"][0]["version_number"] == 2

    def test_patch_foreign_template_rejected(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
        foreign_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template)]},
        )
        with pytest.raises(ValidationError):
            node_crud.update_node(
                eval_node,
                {"config": {"evaluators": [_spec(foreign_eval_template)]}},
                user,
                organization,
                workspace,
            )

    def test_prompt_template_refused(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template)]},
        )
        with pytest.raises(ValidationError, match="only be set on llm_prompt nodes"):
            node_crud.update_node(
                eval_node,
                {"prompt_template": {"messages": []}},
                user,
                organization,
                workspace,
            )

    def test_patch_moves_input_name_to_output(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {
                "evaluators": [
                    _spec(
                        user_eval_template,
                        mapping={"input": "question", "output": "answer"},
                    )
                ]
            },
        )
        old_in_id = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.INPUT, display_name="answer"
        ).id

        node_crud.update_node(
            eval_node,
            {
                "config": {
                    "evaluators": [
                        _spec(
                            user_eval_template,
                            key="answer",
                            mapping={"input": "question", "output": "LLM.response"},
                        )
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        assert Port.no_workspace_objects.filter(
            node=eval_node, direction=PortDirection.OUTPUT, display_name="answer"
        ).exists()
        assert Port.all_objects.get(id=old_in_id).deleted is True

    def test_patch_moves_output_name_to_input(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        eval_node = _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {
                "evaluators": [
                    _spec(user_eval_template, key="quality"),
                    _spec(user_eval_template, key="tone"),
                ]
            },
        )
        old_out_id = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.OUTPUT, display_name="tone"
        ).id

        node_crud.update_node(
            eval_node,
            {
                "config": {
                    "evaluators": [
                        _spec(
                            user_eval_template,
                            mapping={"input": "tone", "output": "LLM.response"},
                        )
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        assert Port.no_workspace_objects.filter(
            node=eval_node, direction=PortDirection.INPUT, display_name="tone"
        ).exists()
        assert Port.all_objects.get(id=old_out_id).deleted is True

    def test_patch_wires_upstream_and_keeps_inbound_edge(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        dynamic_node_template,
        user_eval_template,
    ):
        upstream = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_node_template,
            type=NodeType.ATOMIC,
            name="Upstream",
            config={},
        )
        out_port = Port(
            node=upstream,
            key="custom",
            display_name="out",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        out_port.save(skip_validation=True)
        alt_port = Port(
            node=upstream,
            key="custom",
            display_name="alt",
            direction=PortDirection.OUTPUT,
            data_schema={},
        )
        alt_port.save(skip_validation=True)

        eval_node, _ = node_crud.create_node(
            graph_version,
            {
                "id": uuid.uuid4(),
                "type": NodeType.ATOMIC,
                "name": "Eval",
                "node_template_id": eval_node_template.id,
                "source_node_id": upstream.id,
                "config": {
                    "evaluators": [
                        _spec(
                            user_eval_template,
                            mapping={"input": "question", "output": "Upstream.out"},
                        )
                    ]
                },
            },
            user,
            organization,
            workspace,
        )
        eval_out_in = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.INPUT, display_name="Upstream.out"
        )
        original_edge = Edge.no_workspace_objects.get(
            source_port=out_port, target_port=eval_out_in
        )

        node_crud.update_node(
            eval_node,
            {
                "config": {
                    "evaluators": [
                        _spec(
                            user_eval_template,
                            mapping={
                                "input": "question",
                                "output": "Upstream.out",
                                "context": "Upstream.alt",
                            },
                        )
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        eval_alt_in = Port.no_workspace_objects.get(
            node=eval_node, direction=PortDirection.INPUT, display_name="Upstream.alt"
        )
        assert Edge.no_workspace_objects.filter(
            source_port=alt_port, target_port=eval_alt_in
        ).exists()
        kept_edge = Edge.all_objects.get(id=original_edge.id)
        assert kept_edge.deleted is False


@pytest.mark.django_db
class TestEvalActivation:
    def test_unmapped_required_input_blocks_activation(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {"evaluators": [_spec(user_eval_template, mapping={"input": "question"})]},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        assert any(
            "Node 'Eval'" in msg and "required input 'output' is not mapped" in msg
            for msg in exc_info.value.messages
        )

    def test_no_evaluators_blocks_activation(
        self, graph_version, user, organization, workspace, eval_node_template
    ):
        _create_eval(
            graph_version, user, organization, workspace, eval_node_template, {}
        )
        with pytest.raises(ValidationError, match="add at least one evaluator"):
            validate_version_for_activation(graph_version)

    def test_complete_config_activates(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {
                "evaluators": [
                    _spec(
                        user_eval_template,
                        mapping={"input": "question", "output": "answer"},
                    )
                ]
            },
        )
        validate_version_for_activation(graph_version)

    def test_template_deleted_after_save_blocks_activation(
        self,
        graph_version,
        user,
        organization,
        workspace,
        eval_node_template,
        user_eval_template,
    ):
        _create_eval(
            graph_version,
            user,
            organization,
            workspace,
            eval_node_template,
            {
                "evaluators": [
                    _spec(
                        user_eval_template,
                        mapping={"input": "question", "output": "answer"},
                    )
                ]
            },
        )
        EvalTemplate.no_workspace_objects.filter(id=user_eval_template.id).update(
            deleted=True
        )
        with pytest.raises(ValidationError, match="eval template not found"):
            validate_version_for_activation(graph_version)

    def test_graph_without_eval_nodes_unchanged(self, graph_version, node):
        validate_version_for_activation(graph_version)
