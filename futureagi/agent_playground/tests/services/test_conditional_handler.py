"""DB tests for ConditionalHandler, port sync, view guards, and activation."""

import uuid

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework import status

from agent_playground.management.commands.seed_node_templates import (
    seed_node_templates,
)
from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.node_template import NodeTemplate
from agent_playground.models.port import Port
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.services.engine.analyzer import GraphAnalyzer
from agent_playground.services.handlers.base import DERIVED_PORTS_MESSAGE
from agent_playground.services.node_crud import create_node_with_ports, update_node
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME
from agent_playground.utils.graph import get_exposed_ports_for_versions
from agent_playground.utils.graph_validation import validate_version_for_activation
from agent_playground.utils.version_content import update_version_content


@pytest.fixture
def conditional_template(db) -> NodeTemplate:
    seed_node_templates(NodeTemplate, template_filter=CONDITIONAL_TEMPLATE_NAME)
    return NodeTemplate.no_workspace_objects.get(name=CONDITIONAL_TEMPLATE_NAME)


def _create_conditional(
    version,
    template: NodeTemplate,
    user,
    organization,
    workspace,
    *,
    name: str = "Cond",
    config: dict | None = None,
    ports: list[dict] | None = None,
) -> Node:
    data: dict = {
        "id": uuid.uuid4(),
        "type": NodeType.ATOMIC,
        "name": name,
        "node_template_id": template.id,
        "config": {} if config is None else config,
    }
    if ports is not None:
        data["ports"] = ports
    return create_node_with_ports(version, data, user, organization, workspace)


def _cond_reading_a_output1(
    version, cond_template, upstream_template, user, organization, workspace
) -> tuple[Node, Port, Port]:
    """Upstream A -> Cond, with Cond's config PATCHed to read {{A.output1}}.

    Returns (cond, A's output1 port, Cond's A.output1 input port).
    """
    upstream = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=upstream_template,
        type=NodeType.ATOMIC,
        name="A",
        config={},
    )
    upstream_out = Port.no_workspace_objects.create(
        node=upstream,
        key="output1",
        display_name="output1",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )
    cond = _create_conditional(version, cond_template, user, organization, workspace)
    NodeConnection.no_workspace_objects.create(
        graph_version=version, source_node=upstream, target_node=cond
    )
    row = {"left": "{{A.output1}}", "operator": "==", "right": "yes"}
    update_node(
        cond,
        {"config": {"branches": [{"id": "if", "conditions": [row]}]}},
        user,
        organization,
        workspace,
    )
    in_port = Port.no_workspace_objects.get(
        node=cond, direction=PortDirection.INPUT, display_name="A.output1"
    )
    return cond, upstream_out, in_port


@pytest.mark.unit
class TestConditionalHandler:
    def test_create_seeds_default_config(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        node = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )

        assert len(node.config["branches"]) == 1
        assert node.config["branches"][0]["id"] == "if"

        outputs = {
            p.display_name: p
            for p in Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            )
        }
        assert set(outputs.keys()) == {"if", "else"}
        for p in outputs.values():
            assert p.key == "custom"
            assert p.data_schema == {"type": "object"}
        assert outputs["if"].metadata == {"branch_label": "If", "branch_index": 0}
        assert outputs["else"].metadata == {"branch_label": "Else", "branch_index": 1}

        assert not Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        ).exists()

    def test_create_ports_from_refs(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        cfg = {
            "branches": [
                {
                    "id": "if",
                    "conditions": [
                        {
                            "left": "{{A.response.label}}",
                            "operator": "==",
                            "right": "{{B.response}}",
                        },
                        {
                            "left": "{{question}}",
                            "operator": "is_not_empty",
                        },
                    ],
                }
            ]
        }
        node = _create_conditional(
            graph_version,
            conditional_template,
            user,
            organization,
            workspace,
            config=cfg,
        )

        input_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).values_list("display_name", flat=True)
        )
        assert input_names == {"A.response.label", "B.response", "question"}

    def test_create_ignores_client_ports(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        node = _create_conditional(
            graph_version,
            conditional_template,
            user,
            organization,
            workspace,
            ports=[
                {
                    "id": uuid.uuid4(),
                    "key": "custom",
                    "display_name": "bogus_out",
                    "direction": PortDirection.OUTPUT,
                }
            ],
        )

        output_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            ).values_list("display_name", flat=True)
        )
        assert output_names == {"if", "else"}

    def test_create_invalid_raises(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        with pytest.raises(ValidationError):
            _create_conditional(
                graph_version,
                conditional_template,
                user,
                organization,
                workspace,
                config={"branches": [{"id": "if"}, {"id": "if"}]},
            )

    def test_update_add_branch_keeps_existing_ports(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        node = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )
        before = {
            p.display_name: p.id
            for p in Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            )
        }

        update_node(
            node,
            {
                "config": {
                    "branches": [
                        {"id": "if", "conditions": []},
                        {"id": "else_if_1", "conditions": []},
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        after = {
            p.display_name: p.id
            for p in Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            )
        }
        assert set(after.keys()) == {"if", "else_if_1", "else"}
        assert after["if"] == before["if"]
        assert after["else"] == before["else"]

    def test_update_remove_branch_soft_deletes_port_and_edges(
        self,
        graph_version,
        conditional_template,
        dynamic_node_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version,
            conditional_template,
            user,
            organization,
            workspace,
            config={
                "branches": [
                    {"id": "if", "conditions": []},
                    {"id": "else_if_1", "conditions": []},
                ]
            },
        )
        downstream = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_node_template,
            type=NodeType.ATOMIC,
            name="Target",
            config={},
        )
        target_port = Port.no_workspace_objects.create(
            node=downstream,
            key="custom",
            display_name="Cond.else_if_1",
            direction=PortDirection.INPUT,
        )
        branch_port = Port.no_workspace_objects.get(
            node=cond, direction=PortDirection.OUTPUT, display_name="else_if_1"
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=cond, target_node=downstream
        )
        edge = Edge.no_workspace_objects.create(
            graph_version=graph_version,
            source_port=branch_port,
            target_port=target_port,
        )

        update_node(
            cond,
            {"config": {"branches": [{"id": "if", "conditions": []}]}},
            user,
            organization,
            workspace,
        )

        assert not Port.no_workspace_objects.filter(id=branch_port.id).exists()
        assert not Edge.no_workspace_objects.filter(id=edge.id).exists()

    def test_update_reorder_and_relabel_only_metadata(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version,
            conditional_template,
            user,
            organization,
            workspace,
            config={
                "branches": [
                    {"id": "branch_a", "label": "First", "conditions": []},
                    {"id": "branch_b", "label": "Second", "conditions": []},
                ]
            },
        )
        before_ids = {
            p.display_name: p.id
            for p in Port.no_workspace_objects.filter(
                node=cond, direction=PortDirection.OUTPUT
            )
        }

        update_node(
            cond,
            {
                "config": {
                    "branches": [
                        {"id": "branch_b", "label": "Promoted", "conditions": []},
                        {"id": "branch_a", "label": "Demoted", "conditions": []},
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        after = {
            p.display_name: p
            for p in Port.no_workspace_objects.filter(
                node=cond, direction=PortDirection.OUTPUT
            )
        }
        assert {k: v.id for k, v in after.items()} == before_ids
        assert after["branch_b"].metadata == {
            "branch_label": "Promoted",
            "branch_index": 0,
        }
        assert after["branch_a"].metadata == {
            "branch_label": "Demoted",
            "branch_index": 1,
        }
        assert after["else"].metadata == {"branch_label": "Else", "branch_index": 2}

    def test_update_refs_adds_input_and_edge(
        self,
        graph_version,
        conditional_template,
        node_template,
        user,
        organization,
        workspace,
    ):
        _, upstream_out, in_port = _cond_reading_a_output1(
            graph_version,
            conditional_template,
            node_template,
            user,
            organization,
            workspace,
        )

        assert Edge.no_workspace_objects.filter(
            graph_version=graph_version,
            source_port=upstream_out,
            target_port=in_port,
        ).exists()

    def test_update_dropped_ref_soft_deletes_input_and_edge(
        self,
        graph_version,
        conditional_template,
        node_template,
        user,
        organization,
        workspace,
    ):
        cond, _, in_port = _cond_reading_a_output1(
            graph_version,
            conditional_template,
            node_template,
            user,
            organization,
            workspace,
        )
        edge = Edge.no_workspace_objects.get(target_port=in_port)

        update_node(
            cond,
            {"config": {"branches": [{"id": "if", "conditions": []}]}},
            user,
            organization,
            workspace,
        )

        assert Port.all_objects.get(id=in_port.id).deleted is True
        assert Edge.all_objects.get(id=edge.id).deleted is True
        assert not Port.no_workspace_objects.filter(
            node=cond, direction=PortDirection.INPUT
        ).exists()

    def test_update_new_branch_reconnects_downstream(
        self,
        graph_version,
        conditional_template,
        dynamic_node_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )
        downstream = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_node_template,
            type=NodeType.ATOMIC,
            name="Down",
            config={},
        )
        down_in = Port.no_workspace_objects.create(
            node=downstream,
            key="custom",
            display_name="Cond.else_if_1",
            direction=PortDirection.INPUT,
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=cond, target_node=downstream
        )

        update_node(
            cond,
            {
                "config": {
                    "branches": [
                        {"id": "if", "conditions": []},
                        {"id": "else_if_1", "conditions": []},
                    ]
                }
            },
            user,
            organization,
            workspace,
        )

        new_branch_port = Port.no_workspace_objects.get(
            node=cond, direction=PortDirection.OUTPUT, display_name="else_if_1"
        )
        assert Edge.no_workspace_objects.filter(
            graph_version=graph_version,
            source_port=new_branch_port,
            target_port=down_in,
        ).exists()

    def test_patch_ports_rejected(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )
        before_ids = set(
            Port.no_workspace_objects.filter(
                node=cond, direction=PortDirection.OUTPUT
            ).values_list("id", flat=True)
        )

        with pytest.raises(ValidationError, match=DERIVED_PORTS_MESSAGE):
            update_node(
                cond,
                {
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "custom",
                            "display_name": "manual",
                            "direction": PortDirection.OUTPUT,
                        }
                    ]
                },
                user,
                organization,
                workspace,
            )

        after_ids = set(
            Port.no_workspace_objects.filter(
                node=cond, direction=PortDirection.OUTPUT
            ).values_list("id", flat=True)
        )
        assert after_ids == before_ids

    def test_patch_config_and_ports_rolls_back(
        self,
        authenticated_client,
        graph,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )
        original_config = cond.config
        original_port_ids = set(
            Port.no_workspace_objects.filter(node=cond).values_list("id", flat=True)
        )

        url = reverse(
            "graph-version-node-detail",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": cond.id,
            },
        )
        response = authenticated_client.patch(
            url,
            {
                "config": {
                    "branches": [
                        {"id": "if", "conditions": []},
                        {"id": "else_if_1", "conditions": []},
                    ]
                },
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "manual",
                        "direction": PortDirection.OUTPUT,
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DERIVED_PORTS_MESSAGE in str(response.data)
        cond.refresh_from_db()
        assert cond.config == original_config
        current_port_ids = set(
            Port.no_workspace_objects.filter(node=cond).values_list("id", flat=True)
        )
        assert current_port_ids == original_port_ids

    def test_patch_prompt_template_rejected(
        self,
        authenticated_client,
        graph,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )
        url = reverse(
            "graph-version-node-detail",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": cond.id,
            },
        )
        response = authenticated_client.patch(
            url,
            {
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello {{x}}"}],
                        }
                    ]
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not PromptTemplateNode.no_workspace_objects.filter(node=cond).exists()

    def test_create_branch_without_id_rejected(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        with pytest.raises(ValidationError):
            _create_conditional(
                graph_version,
                conditional_template,
                user,
                organization,
                workspace,
                config={"branches": [{"label": "x"}]},
            )

    def test_snapshot_non_dict_config_rejected(
        self,
        graph,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        with pytest.raises(ValidationError):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=[
                    {
                        "id": uuid.uuid4(),
                        "type": NodeType.ATOMIC,
                        "name": "Cond",
                        "node_template_id": conditional_template.id,
                        "config": [1],
                    }
                ],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_port_rename_view_rejected(
        self,
        authenticated_client,
        graph,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version, conditional_template, user, organization, workspace
        )
        port = Port.no_workspace_objects.get(
            node=cond, direction=PortDirection.OUTPUT, display_name="if"
        )
        url = reverse(
            "graph-version-port-update",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "port_id": port.id,
            },
        )
        response = authenticated_client.patch(
            url, {"display_name": "renamed"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DERIVED_PORTS_MESSAGE in str(response.data)
        port.refresh_from_db()
        assert port.display_name == "if"

    def test_snapshot_creates_edges_by_name(
        self,
        graph,
        graph_version,
        conditional_template,
        dynamic_node_template,
        user,
        organization,
        workspace,
    ):
        cond_id = uuid.uuid4()
        down_id = uuid.uuid4()
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=[
                {
                    "id": cond_id,
                    "type": NodeType.ATOMIC,
                    "name": "Cond",
                    "node_template_id": conditional_template.id,
                    "config": {
                        "branches": [
                            {
                                "id": "if",
                                "conditions": [
                                    {"left": "{{q}}", "operator": "is_not_empty"}
                                ],
                            }
                        ]
                    },
                    "ports": [
                        {
                            "key": "custom",
                            "display_name": "ignored_client_port",
                            "direction": PortDirection.OUTPUT,
                        }
                    ],
                },
                {
                    "id": down_id,
                    "type": NodeType.ATOMIC,
                    "name": "Down",
                    "node_template_id": dynamic_node_template.id,
                    "config": {},
                    "ports": [
                        {
                            "key": "custom",
                            "display_name": "Cond.if",
                            "direction": PortDirection.INPUT,
                        }
                    ],
                },
            ],
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=[
                {"source_node_id": cond_id, "target_node_id": down_id}
            ],
            user=user,
            organization=organization,
            workspace=workspace,
        )

        edges = list(
            Edge.no_workspace_objects.filter(
                graph_version=graph_version
            ).select_related("source_port", "target_port")
        )
        assert len(edges) == 1
        assert edges[0].source_port.node_id == cond_id
        assert edges[0].source_port.display_name == "if"
        assert edges[0].target_port.node_id == down_id
        assert edges[0].target_port.display_name == "Cond.if"

    def test_activation_errors_incomplete_rows(
        self,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        _create_conditional(
            graph_version,
            conditional_template,
            user,
            organization,
            workspace,
            config={
                "branches": [
                    {
                        "id": "if",
                        "conditions": [{"left": "", "operator": ""}],
                    }
                ]
            },
        )

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)

        joined = " ".join(exc_info.value.messages)
        assert "Node 'Cond'" in joined

    def test_activation_error_unbound_connection(
        self,
        graph_version,
        conditional_template,
        dynamic_node_template,
        user,
        organization,
        workspace,
    ):
        cond = _create_conditional(
            graph_version,
            conditional_template,
            user,
            organization,
            workspace,
            config={
                "branches": [
                    {
                        "id": "if",
                        "conditions": [
                            {"left": "{{q}}", "operator": "==", "right": "ok"}
                        ],
                    }
                ]
            },
        )
        downstream = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_node_template,
            type=NodeType.ATOMIC,
            name="Down",
            config={},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=cond, target_node=downstream
        )

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)

        joined = " ".join(exc_info.value.messages)
        assert "{{Cond.<branch>}}" in joined

        # Adding a bound edge clears the error.
        if_port = Port.no_workspace_objects.get(
            node=cond, direction=PortDirection.OUTPUT, display_name="if"
        )
        down_in = Port.no_workspace_objects.create(
            node=downstream,
            key="custom",
            display_name="Cond.if",
            direction=PortDirection.INPUT,
        )
        Edge.no_workspace_objects.create(
            graph_version=graph_version, source_port=if_port, target_port=down_in
        )
        validate_version_for_activation(graph_version)


def _branch(branch_id: str, left: str) -> dict:
    return {
        "id": branch_id,
        "conditions": [{"left": left, "operator": "==", "right": "yes"}],
    }


def _activate_with_nodes(
    graph, graph_version, nodes_data, connections, user, organization, workspace
):
    update_version_content(
        graph=graph,
        version=graph_version,
        nodes_data=nodes_data,
        new_status=GraphVersionStatus.ACTIVE,
        commit_message=None,
        node_connections_data=connections,
        user=user,
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.unit
class TestUnconnectedBranchPortsNotExposed:
    """Unconnected If/Else branch ports are routing ports, not graph outputs."""

    def _nested_graph(self, conditional_template, dynamic_node_template):
        outer, inner, down = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        nodes_data = [
            {
                "id": outer,
                "type": NodeType.ATOMIC,
                "name": "Outer",
                "node_template_id": conditional_template.id,
                "config": {"branches": [_branch("if", "{{q}}")]},
            },
            {
                "id": inner,
                "type": NodeType.ATOMIC,
                "name": "Inner",
                "node_template_id": conditional_template.id,
                "config": {"branches": [_branch("if", "{{Outer.if}}")]},
            },
            {
                "id": down,
                "type": NodeType.ATOMIC,
                "name": "Down",
                "node_template_id": dynamic_node_template.id,
                "config": {},
                "ports": [
                    {
                        "key": "custom",
                        "display_name": "Inner.if",
                        "direction": PortDirection.INPUT,
                    },
                    {
                        "key": "custom",
                        "display_name": "result",
                        "direction": PortDirection.OUTPUT,
                    },
                ],
            },
        ]
        connections = [
            {"source_node_id": outer, "target_node_id": inner},
            {"source_node_id": inner, "target_node_id": down},
        ]
        return nodes_data, connections

    def test_activation_with_two_unconnected_else_ports(
        self,
        graph,
        graph_version,
        conditional_template,
        dynamic_node_template,
        user,
        organization,
        workspace,
    ):
        nodes_data, connections = self._nested_graph(
            conditional_template, dynamic_node_template
        )

        _activate_with_nodes(
            graph,
            graph_version,
            nodes_data,
            connections,
            user,
            organization,
            workspace,
        )

        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.ACTIVE
        exposed = get_exposed_ports_for_versions([graph_version.id])[graph_version.id]
        assert [
            p["display_name"] for p in exposed if p["direction"] == PortDirection.OUTPUT
        ] == ["result"]
        topology = GraphAnalyzer.analyze(graph_version.id)
        assert [p.display_name for p in topology.unconnected_output_ports] == ["result"]

    def test_activation_with_same_unconnected_branch_id(
        self,
        graph,
        graph_version,
        conditional_template,
        user,
        organization,
        workspace,
    ):
        nodes_data = [
            {
                "id": uuid.uuid4(),
                "type": NodeType.ATOMIC,
                "name": name,
                "node_template_id": conditional_template.id,
                "config": {"branches": [_branch("check", "{{q}}")]},
            }
            for name in ("CondA", "CondB")
        ]

        _activate_with_nodes(
            graph, graph_version, nodes_data, [], user, organization, workspace
        )

        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.ACTIVE

    def test_duplicate_unconnected_non_branch_outputs_still_rejected(
        self,
        graph,
        graph_version,
        conditional_template,
        dynamic_node_template,
        user,
        organization,
        workspace,
    ):
        nodes_data = [
            {
                "id": uuid.uuid4(),
                "type": NodeType.ATOMIC,
                "name": name,
                "node_template_id": dynamic_node_template.id,
                "config": {},
                "ports": [
                    {
                        "key": "custom",
                        "display_name": "else",
                        "direction": PortDirection.OUTPUT,
                    }
                ],
            }
            for name in ("A", "B")
        ]

        with pytest.raises(
            ValidationError, match="Duplicate exposed output port display name"
        ):
            _activate_with_nodes(
                graph, graph_version, nodes_data, [], user, organization, workspace
            )
