"""API tests for eval node CRUD, port rename rejection and snapshot rollback."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import PortDirection
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.port import Port
from agent_playground.tests.conftest import _make_eval_check_template, _spec


def _node_create_url(graph: Any, version: Any) -> str:
    return reverse(
        "graph-version-node-create",
        kwargs={"pk": graph.id, "version_id": version.id},
    )


def _node_detail_url(graph: Any, version: Any, node_id: Any) -> str:
    return reverse(
        "graph-version-node-detail",
        kwargs={"pk": graph.id, "version_id": version.id, "node_id": node_id},
    )


def _port_update_url(graph: Any, version: Any, port_id: Any) -> str:
    return reverse(
        "graph-version-port-update",
        kwargs={"pk": graph.id, "version_id": version.id, "port_id": port_id},
    )


@pytest.mark.unit
class TestEvalNodeAPI:
    def test_create_returns_derived_ports_and_pin(
        self,
        authenticated_client,
        graph,
        graph_version,
        eval_node_template,
        user_eval_template,
    ):
        node_id = str(uuid.uuid4())
        response = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Eval",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(user_eval_template)]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        result = response.data["result"]
        assert result["config"]["evaluators"][0]["version_number"] == 2
        assert {p["display_name"] for p in result["ports"]} == {
            "quality",
            "passthrough",
            "question",
            "LLM.response",
        }

    def test_create_with_foreign_template_returns_400(
        self,
        authenticated_client,
        graph,
        graph_version,
        eval_node_template,
        foreign_eval_template,
    ):
        node_id = str(uuid.uuid4())
        response = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Eval",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(foreign_eval_template)]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "eval template not found" in str(response.data)
        assert not Node.no_workspace_objects.filter(id=node_id).exists()

    def test_patch_config_returns_new_ports(
        self,
        authenticated_client,
        graph,
        graph_version,
        eval_node_template,
        user_eval_template,
    ):
        node_id = str(uuid.uuid4())
        create_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Eval",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(user_eval_template)]},
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED

        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node_id),
            {
                "config": {
                    "evaluators": [
                        _spec(user_eval_template),
                        _spec(user_eval_template, key="tone"),
                    ]
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "tone" in {p["display_name"] for p in response.data["result"]["ports"]}

    def test_patch_ports_returns_400(
        self,
        authenticated_client,
        graph,
        graph_version,
        eval_node_template,
        user_eval_template,
    ):
        node_id = str(uuid.uuid4())
        create_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Eval",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(user_eval_template)]},
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED
        ports_before = set(
            Port.no_workspace_objects.filter(node_id=node_id).values_list(
                "id", "display_name"
            )
        )

        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node_id),
            {"ports": []},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        ports_after = set(
            Port.no_workspace_objects.filter(node_id=node_id).values_list(
                "id", "display_name"
            )
        )
        assert ports_after == ports_before

    def test_rename_eval_port_returns_400(
        self,
        authenticated_client,
        graph,
        graph_version,
        eval_node_template,
        user_eval_template,
    ):
        node_id = str(uuid.uuid4())
        create_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Eval",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(user_eval_template)]},
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED
        quality_port = Port.no_workspace_objects.get(
            node_id=node_id, display_name="quality"
        )

        response = authenticated_client.patch(
            _port_update_url(graph, graph_version, quality_port.id),
            {"display_name": "x"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        quality_port.refresh_from_db()
        assert quality_port.display_name == "quality"

    def test_snapshot_with_foreign_template_rolls_back(
        self,
        authenticated_client,
        graph,
        eval_node_template,
        foreign_eval_template,
    ):
        version_count = GraphVersion.no_workspace_objects.filter(graph=graph).count()
        url = reverse("graph-versions", kwargs={"pk": str(graph.id)})
        response = authenticated_client.post(
            url,
            {
                "nodes": [
                    {
                        "id": str(uuid.uuid4()),
                        "type": "atomic",
                        "name": "Eval",
                        "node_template_id": str(eval_node_template.id),
                        "config": {"evaluators": [_spec(foreign_eval_template)]},
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "eval template not found" in str(response.data)
        assert (
            GraphVersion.no_workspace_objects.filter(graph=graph).count()
            == version_count
        )

    def test_create_ignores_user_home_org_templates(
        self,
        authenticated_client,
        graph,
        graph_version,
        eval_node_template,
        home_org_workspace,
        user_eval_template,
    ):
        home_template = _make_eval_check_template(
            home_org_workspace.organization, "ap-node-home-org-check"
        )
        url = _node_create_url(graph, graph_version)

        bad_resp = authenticated_client.post(
            url,
            {
                "id": str(uuid.uuid4()),
                "type": "atomic",
                "name": "EvalHome",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(home_template)]},
            },
            format="json",
        )
        assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "eval template not found" in str(bad_resp.data)

        ok_resp = authenticated_client.post(
            url,
            {
                "id": str(uuid.uuid4()),
                "type": "atomic",
                "name": "EvalGraphOrg",
                "node_template_id": str(eval_node_template.id),
                "config": {"evaluators": [_spec(user_eval_template)]},
            },
            format="json",
        )
        assert ok_resp.status_code == status.HTTP_201_CREATED

    def test_snapshot_derives_ports_and_pins_version(
        self,
        authenticated_client,
        graph,
        eval_node_template,
        user_eval_template,
    ):
        node_id = str(uuid.uuid4())
        url = reverse("graph-versions", kwargs={"pk": str(graph.id)})
        response = authenticated_client.post(
            url,
            {
                "nodes": [
                    {
                        "id": node_id,
                        "type": "atomic",
                        "name": "Eval",
                        "node_template_id": str(eval_node_template.id),
                        "config": {"evaluators": [_spec(user_eval_template)]},
                        "ports": [
                            {
                                "id": str(uuid.uuid4()),
                                "key": "custom",
                                "display_name": "x",
                                "direction": "output",
                            }
                        ],
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        node = Node.no_workspace_objects.get(id=node_id)
        ports = {
            (p.direction, p.display_name)
            for p in Port.no_workspace_objects.filter(node=node)
        }
        assert ports == {
            (PortDirection.OUTPUT, "quality"),
            (PortDirection.OUTPUT, "passthrough"),
            (PortDirection.INPUT, "question"),
            (PortDirection.INPUT, "LLM.response"),
        }
        assert node.config["evaluators"][0]["version_number"] == 2
