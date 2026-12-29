"""The web builder writes back the steps it has no form for as it read them.

``_as_the_builder_sends`` repeats what frontend/src/sections/agent-playground/
utils/versionPayloadUtils.js (parse and build) does with those steps.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.urls import reverse
from rest_framework import status

from agent_playground.models.edge import Edge
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node_template import NodeTemplate
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE
from agent_playground.tests.code_node_helpers import (
    VALID_CONFIG,
    code_on,  # noqa: F401
    code_template,  # noqa: F401
)
from agent_playground.tests.conftest import _spec

BRANCHES = {
    "branches": [
        {
            "id": "refund",
            "label": "Refund",
            "logical_operator": "and",
            "conditions": [
                {"left": "{{topic}}", "operator": "contains", "right": "refund"}
            ],
        }
    ]
}


def _port(name: str, direction: str, **values: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "key": "custom",
        "display_name": name,
        "direction": direction,
        **values,
    }


def _step(name: str, template: NodeTemplate, config: dict, ports: list | None = None):
    return {
        "id": str(uuid.uuid4()),
        "type": "atomic",
        "name": name,
        "node_template_id": str(template.id),
        "config": config,
        "position": {"x": 1, "y": 2},
        "ports": ports or [],
    }


def _as_the_builder_sends(version: dict[str, Any]) -> dict[str, Any]:
    """A new draft: every node gets a new id, everything else is kept."""
    ids = {str(node["id"]): str(uuid.uuid4()) for node in version["nodes"]}
    port_fields = (
        "id",
        "key",
        "display_name",
        "direction",
        "data_schema",
        "required",
        "default_value",
        "metadata",
    )
    return {
        "status": "draft",
        "nodes": [
            {
                "id": ids[str(node["id"])],
                "type": "atomic",
                "name": node["name"],
                "position": node["position"],
                "node_template_id": node["node_template_id"],
                "config": node["config"],
                "ports": [
                    {field: port[field] for field in port_fields}
                    for port in node["ports"]
                ],
            }
            for node in version["nodes"]
        ],
        "node_connections": [
            {
                "source_node_id": ids[str(connection["source_node_id"])],
                "target_node_id": ids[str(connection["target_node_id"])],
            }
            for connection in version["node_connections"]
        ],
    }


def _content(version: dict[str, Any]) -> list[dict[str, Any]]:
    """What a step is, apart from the ids that belong to one version."""
    return sorted(
        (
            {
                "name": node["name"],
                "template": node["node_template_name"],
                "config": node["config"],
                "position": node["position"],
                "ports": sorted(
                    (
                        port["direction"],
                        port["display_name"],
                        port["key"],
                        str(port["data_schema"]),
                        port["required"],
                        str(port["default_value"]),
                        str(port["metadata"]),
                    )
                    for port in node["ports"]
                ),
            }
            for node in version["nodes"]
        ),
        key=lambda node: node["name"],
    )


def _wiring(version_id: Any) -> list[tuple[str, str, str, str]]:
    return sorted(
        Edge.no_workspace_objects.filter(graph_version_id=version_id).values_list(
            "source_port__node__name",
            "source_port__display_name",
            "target_port__node__name",
            "target_port__display_name",
        )
    )


@pytest.mark.unit
def test_a_new_draft_from_the_builder_keeps_every_api_step(
    authenticated_client,
    graph,
    eval_node_template,
    user_eval_template,
    code_on,  # noqa: F811
    code_template,  # noqa: F811
):
    stored = {k: v for k, v in CONDITIONAL_TEMPLATE.items() if k != "ui"}
    conditional_template = NodeTemplate.no_workspace_objects.create(**stored)
    spec = _spec(
        user_eval_template, mapping={"input": "question", "output": "Check.refund"}
    )
    check = _step("Check", conditional_template, BRANCHES)
    score = _step("Score", eval_node_template, {"evaluators": [spec]})
    clean = _step(
        "Clean",
        code_template,
        VALID_CONFIG,
        [
            _port("Check.else", "input", data_schema={"type": "object"}),
            _port("tone", "input", required=False, default_value="calm"),
        ],
    )
    url = reverse("graph-versions", kwargs={"pk": str(graph.id)})

    def post(payload):
        response = authenticated_client.post(url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.data
        detail = authenticated_client.get(
            reverse(
                "graph-version-detail",
                kwargs={
                    "pk": str(graph.id),
                    "version_id": str(response.data["result"]["id"]),
                },
            )
        )
        assert detail.status_code == status.HTTP_200_OK
        return detail.json()["result"]

    first = post(
        {
            "nodes": [check, score, clean],
            "node_connections": [
                {"source_node_id": check["id"], "target_node_id": score["id"]},
                {"source_node_id": check["id"], "target_node_id": clean["id"]},
            ],
        }
    )
    assert {node["node_template_name"] for node in first["nodes"]} == {
        "conditional",
        "eval",
        "code_execution",
    }
    wiring = _wiring(first["id"])
    assert ("Check", "refund", "Score", "Check.refund") in wiring
    assert ("Check", "else", "Clean", "Check.else") in wiring

    second = post(_as_the_builder_sends(first))

    assert second["id"] != first["id"]
    assert GraphVersion.no_workspace_objects.filter(graph=graph).count() == 2
    assert _content(second) == _content(first)
    assert _wiring(second["id"]) == wiring

    # Renaming Check in the builder renames it in the settings that name it. The
    # inputs it read before are sent with it and must not stay behind.
    renamed = _as_the_builder_sends(second)
    sent = {node["name"]: node for node in renamed["nodes"]}
    sent["Check"]["name"] = "Triage"
    sent["Score"]["config"]["evaluators"][0]["mapping"]["output"] = "Triage.refund"
    third = post(renamed)

    wiring = _wiring(third["id"])
    assert ("Triage", "refund", "Score", "Triage.refund") in wiring
    [score] = [node for node in third["nodes"] if node["name"] == "Score"]
    assert {
        port["display_name"] for port in score["ports"] if port["direction"] == "input"
    } == {"question", "Triage.refund"}
