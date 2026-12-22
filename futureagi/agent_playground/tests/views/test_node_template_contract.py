"""Tests for the node-template list contract and node_template_name on node reads."""

from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import NodeType, PortMode
from agent_playground.models.node import Node
from agent_playground.models.node_template import NodeTemplate
from agent_playground.services.handlers import _registry as handler_registry
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.templates import _registry as template_registry

LIST_URL = "node-template-list"
OFF_REASON = "Turned off on this deployment."


class _DerivingHandler(NodePortHandler):
    derives_ports = True

    def handle(self, node, data, user, organization, workspace, skip_validation=True):
        return None


def _definition(name: str, **overrides: Any) -> dict[str, Any]:
    definition = {
        "name": name,
        "display_name": "Code Name",
        "description": "Code description",
        "icon": None,
        "categories": ["code"],
        "input_definition": [],
        "output_definition": [{"key": "result", "data_schema": {}}],
        "input_mode": PortMode.DYNAMIC,
        "output_mode": PortMode.STRICT,
        "config_schema": {"type": "object"},
    }
    definition.update(overrides)
    return definition


def _row(name: str, display_name: str, **fields: Any) -> NodeTemplate:
    return NodeTemplate.no_workspace_objects.create(
        name=name,
        display_name=display_name,
        description="Stored description",
        categories=["stored"],
        input_definition=[],
        output_definition=fields.pop(
            "output_definition", [{"key": "result", "data_schema": {}}]
        ),
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.STRICT,
        config_schema=fields.pop(
            "config_schema", {"type": "object", "properties": {"a": {}}}
        ),
        **fields,
    )


def _templates(client) -> list[dict[str, Any]]:
    response = client.get(reverse(LIST_URL))
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data["result"]["node_templates"]


def _by_name(templates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in templates}


@pytest.mark.unit
class TestNodeTemplateListContract:
    def test_defaults_for_template_without_ui(self, authenticated_client):
        row = _row("plain", "Plain")

        entry = _by_name(_templates(authenticated_client))["plain"]

        assert entry["contract_version"] == 1
        assert entry["display_name"] == "Plain"
        assert entry["description"] == "Stored description"
        assert entry["categories"] == ["stored"]
        assert entry["presentation"] == {
            "icon": "generic",
            "color": "neutral",
            "palette_order": 100,
            "output_handles": "single",
            "port_label": None,
            "run_output": None,
        }
        assert entry["form"] == {
            "config_schema": row.config_schema,
            "ui_schema": {},
            "default_config": {},
        }
        assert entry["ports"] == {"derives_ports": False}
        assert entry["availability"] == {
            "palette": True,
            "editable": True,
            "reason": None,
        }

    def test_code_registry_values_win(self, authenticated_client, monkeypatch):
        form = {
            "config_schema": {"type": "object", "properties": {"n": {"maximum": 3}}},
            "ui_schema": {"n": {"ui:title": "N"}},
            "default_config": {"n": 1},
        }
        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY,
            "coded",
            _definition(
                "coded",
                ui={
                    "presentation": {"icon": "branch", "palette_order": 5},
                    "form": form,
                },
            ),
        )
        monkeypatch.setitem(
            handler_registry._TEMPLATE_HANDLERS, "coded", _DerivingHandler()
        )
        _row("coded", "Stored Name")

        entry = _by_name(_templates(authenticated_client))["coded"]

        assert entry["display_name"] == "Code Name"
        assert entry["description"] == "Code description"
        assert entry["categories"] == ["code"]
        assert entry["presentation"]["icon"] == "branch"
        assert entry["presentation"]["palette_order"] == 5
        assert entry["presentation"]["color"] == "neutral"
        assert entry["form"] == form
        assert entry["ports"]["derives_ports"] is True

    def test_llm_prompt_presentation(self, authenticated_client, llm_node_template):
        entry = _by_name(_templates(authenticated_client))["llm_prompt"]

        assert entry["presentation"] == {
            "icon": "prompt",
            "color": "warning",
            "palette_order": 10,
            "output_handles": "single",
            "port_label": None,
            "run_output": None,
        }
        assert entry["form"]["ui_schema"] == {}
        assert entry["form"]["default_config"] == {}

    def test_eval_presentation_and_form(
        self, authenticated_client, eval_node_template
    ):
        entry = _by_name(_templates(authenticated_client))["eval"]

        assert entry["presentation"]["icon"] == "eval"
        assert entry["presentation"]["run_output"]["layout"] == "columns"
        assert entry["presentation"]["run_output"]["ports"]["*"] == "eval-result"
        assert entry["form"]["ui_schema"] == {
            "evaluators": {"ui:widget": "eval-picker"}
        }
        assert entry["form"]["default_config"] == {"evaluators": []}
        assert entry["form"]["config_schema"]["properties"]["evaluators"][
            "maxItems"
        ] == 10
        assert entry["ports"] == {"derives_ports": True}

    def test_ordered_by_palette_order_then_display_name(
        self, authenticated_client, llm_node_template, monkeypatch
    ):
        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY,
            "late",
            _definition(
                "late",
                display_name="Aaa Late",
                ui={"presentation": {"palette_order": 500}},
            ),
        )
        _row("late", "Aaa Late")
        _row("zeta", "Zeta")
        _row("alpha", "Alpha")

        names = [t["name"] for t in _templates(authenticated_client)]

        assert names == ["llm_prompt", "alpha", "zeta", "late"]

    def test_unavailable_template_is_listed_with_reason(
        self, authenticated_client, monkeypatch
    ):
        seen_requests: list[Any] = []

        def available(request):
            seen_requests.append(request)
            return {"palette": False, "editable": False, "reason": OFF_REASON}

        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY,
            "gated",
            _definition("gated", ui={"available": available}),
        )
        _row("gated", "Gated")

        entry = _by_name(_templates(authenticated_client))["gated"]

        assert entry["availability"] == {
            "palette": False,
            "editable": False,
            "reason": OFF_REASON,
        }
        assert seen_requests and seen_requests[0] is not None

    def test_partial_availability_gets_the_defaults(
        self, authenticated_client, monkeypatch
    ):
        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY,
            "half",
            _definition("half", ui={"available": lambda request: {"palette": False}}),
        )
        _row("half", "Half")

        entry = _by_name(_templates(authenticated_client))["half"]

        assert entry["availability"] == {
            "palette": False,
            "editable": True,
            "reason": None,
        }

    def test_detail_serves_the_same_code_copy_as_the_list(
        self, authenticated_client, monkeypatch
    ):
        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY, "coded", _definition("coded")
        )
        row = _row("coded", "Stored Name")

        listed = _by_name(_templates(authenticated_client))["coded"]
        response = authenticated_client.get(
            reverse("node-template-detail", kwargs={"pk": row.id})
        )

        assert response.status_code == status.HTTP_200_OK
        detail = response.data["result"]
        copy = ("display_name", "description", "categories")
        assert {f: detail[f] for f in copy} == {f: listed[f] for f in copy}
        assert detail["display_name"] == "Code Name"
        assert detail["config_schema"] == row.config_schema
        assert "presentation" not in detail


def _version_url(version) -> str:
    return reverse(
        "graph-version-detail",
        kwargs={"pk": version.graph_id, "version_id": version.id},
    )


def _atomic(version, template, name: str) -> Node:
    return Node.no_workspace_objects.create(
        graph_version=version,
        node_template=template,
        type=NodeType.ATOMIC,
        name=name,
        config={},
        position={"x": 0, "y": 0},
    )


@pytest.mark.unit
class TestNodeTemplateName:
    def test_node_detail_has_template_name(
        self, authenticated_client, graph, graph_version, node
    ):
        url = reverse(
            "graph-version-node-detail",
            kwargs={"pk": graph.id, "version_id": graph_version.id, "node_id": node.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["node_template_name"] == "test_template"

    def test_version_detail_names_atomic_and_nulls_subgraph(
        self, authenticated_client, graph_version, node, subgraph_node
    ):
        response = authenticated_client.get(_version_url(graph_version))

        assert response.status_code == status.HTTP_200_OK, response.data
        names = {
            n["name"]: n["node_template_name"] for n in response.data["result"]["nodes"]
        }
        assert names == {"Test Node": "test_template", "Subgraph Node": None}

    def test_version_detail_has_no_per_node_template_query(
        self,
        authenticated_client,
        graph_version,
        node_template,
        dynamic_node_template,
        extensible_node_template,
    ):
        _atomic(graph_version, node_template, "One")
        with CaptureQueriesContext(connection) as one:
            authenticated_client.get(_version_url(graph_version))

        _atomic(graph_version, dynamic_node_template, "Two")
        _atomic(graph_version, extensible_node_template, "Three")
        with CaptureQueriesContext(connection) as three:
            response = authenticated_client.get(_version_url(graph_version))

        assert {n["node_template_name"] for n in response.data["result"]["nodes"]} == {
            "test_template",
            "dynamic_template",
            "extensible_template",
        }
        assert len(three) == len(one)
