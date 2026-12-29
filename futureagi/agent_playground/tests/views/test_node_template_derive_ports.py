"""Tests for POST /agent-playground/node-templates/{name}/derive-ports/."""

import uuid
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import PortMode
from agent_playground.models.node_template import NodeTemplate
from agent_playground.models.port import Port
from agent_playground.services.handlers import _registry as handler_registry
from agent_playground.services.handlers.base import (
    DERIVED_PORTS_MESSAGE,
    DerivedPort,
    DerivedPorts,
    NodePortHandler,
)
from agent_playground.templates import _registry as template_registry

NAME = "echo_test"
OFF_REASON = "Echo is turned off here."
WRITE_SQL = ("INSERT", "UPDATE", "DELETE")


class _EchoHandler(NodePortHandler):
    derives_ports = True

    def __init__(self) -> None:
        self.scopes: list[tuple[Any, Any]] = []

    def handle(self, node, data, user, organization, workspace, skip_validation=True):
        return None

    def derive_ports(self, config: Any) -> DerivedPorts:
        return DerivedPorts(
            inputs=[DerivedPort(name=ref) for ref in config.get("inputs", [])],
            outputs=[
                DerivedPort(name=name, metadata={"label": name.title()})
                for name in config.get("outputs", [])
            ],
        )

    def config_errors(self, config, organization, workspace) -> list[str]:
        self.scopes.append((organization, workspace))
        if config.get("raise"):
            raise ValidationError(["Raised error"])
        return ["Bad output name"] if "bad" in config.get("outputs", []) else []


@pytest.fixture
def echo(db, monkeypatch):
    handler = _EchoHandler()
    monkeypatch.setitem(handler_registry._TEMPLATE_HANDLERS, NAME, handler)
    NodeTemplate.no_workspace_objects.create(
        name=NAME,
        display_name="Echo",
        description="",
        categories=[],
        input_definition=[],
        output_definition=[],
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.DYNAMIC,
        config_schema={
            "type": "object",
            "properties": {
                "outputs": {"type": "array", "items": {"type": "string"}},
                "inputs": {"type": "array", "items": {"type": "string"}},
                "raise": {"type": "boolean"},
            },
            "required": ["outputs"],
        },
    )
    return handler


def _url(name: str = NAME) -> str:
    return reverse("node-template-derive-ports", kwargs={"name": name})


def _post(client, body: Any, name: str = NAME):
    return client.post(_url(name), body, format="json")


@pytest.mark.unit
class TestDerivePorts:
    def test_returns_derived_ports(self, authenticated_client, echo):
        response = _post(
            authenticated_client,
            {"config": {"outputs": ["yes", "no"], "inputs": ["Src.out"]}},
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"] == {
            "derives_ports": True,
            "inputs": [{"name": "Src.out"}],
            "outputs": [
                {"name": "yes", "metadata": {"label": "Yes"}},
                {"name": "no", "metadata": {"label": "No"}},
            ],
            "errors": [],
        }

    def test_writes_nothing(self, authenticated_client, echo):
        with CaptureQueriesContext(connection) as queries:
            response = _post(authenticated_client, {"config": {"outputs": ["a"]}})

        assert response.status_code == status.HTTP_200_OK
        writes = [
            q["sql"] for q in queries if q["sql"].lstrip().upper().startswith(WRITE_SQL)
        ]
        assert writes == []

    def test_scope_comes_from_the_request(
        self, authenticated_client, echo, organization, workspace
    ):
        _post(authenticated_client, {"config": {"outputs": []}})

        assert echo.scopes == [(organization, workspace)]

    def test_partial_schema_check_ignores_required(self, authenticated_client, echo):
        response = _post(authenticated_client, {"config": {}})

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["errors"] == []

    def test_schema_errors_are_returned_not_raised(self, authenticated_client, echo):
        response = _post(authenticated_client, {"config": {"outputs": "yes"}})

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["errors"] and result["errors"][0].startswith("Invalid config")
        assert result["inputs"] == [] and result["outputs"] == []
        assert echo.scopes == []

    def test_handler_errors_are_returned(self, authenticated_client, echo):
        response = _post(authenticated_client, {"config": {"outputs": ["bad"]}})

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["errors"] == ["Bad output name"]
        assert response.data["result"]["outputs"] == []

    def test_handler_validation_error_is_returned(self, authenticated_client, echo):
        response = _post(
            authenticated_client, {"config": {"outputs": ["a"], "raise": True}}
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["errors"] == ["Raised error"]

    def test_invalid_stored_schema_is_an_error_not_a_500(
        self, authenticated_client, echo
    ):
        NodeTemplate.no_workspace_objects.filter(name=NAME).update(
            config_schema={"type": "not-a-type"}
        )

        response = _post(authenticated_client, {"config": {"outputs": ["a"]}})

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["errors"] == [
            "This node type has an invalid config schema."
        ]
        assert response.data["result"]["outputs"] == []
        assert echo.scopes == []

    def test_template_without_derived_ports(self, authenticated_client, node_template):
        response = _post(authenticated_client, {"config": {}}, name="test_template")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == {
            "derives_ports": False,
            "inputs": [],
            "outputs": [],
            "errors": [],
        }

    def test_unknown_template_is_404(self, authenticated_client, echo):
        response = _post(authenticated_client, {"config": {}}, name="missing")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_deleted_template_is_404(self, authenticated_client, echo):
        NodeTemplate.no_workspace_objects.filter(name=NAME).update(deleted=True)

        response = _post(authenticated_client, {"config": {}})

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("body", [{"config": []}, {"config": "x"}, {}])
    def test_non_object_config_is_400(self, authenticated_client, echo, body):
        response = _post(authenticated_client, body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize("field", ["node_id", "graph_id", "version_id"])
    def test_ids_are_not_accepted(self, authenticated_client, echo, field):
        body = {"config": {}, field: "00000000-0000-0000-0000-000000000000"}

        response = _post(authenticated_client, body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert echo.scopes == []

    def test_unavailable_template_is_400_with_reason(
        self, authenticated_client, echo, monkeypatch
    ):
        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY,
            NAME,
            {
                "name": NAME,
                "display_name": "Echo",
                "description": "",
                "icon": None,
                "categories": [],
                "input_definition": [],
                "output_definition": [],
                "input_mode": PortMode.DYNAMIC,
                "output_mode": PortMode.DYNAMIC,
                "config_schema": {},
                "ui": {
                    "available": lambda request: {
                        "palette": False,
                        "editable": False,
                        "reason": OFF_REASON,
                    }
                },
            },
        )

        response = _post(authenticated_client, {"config": {"outputs": ["a"]}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert OFF_REASON in str(response.data)
        assert echo.scopes == []

    def test_requires_authentication(self, api_client, echo):
        response = _post(api_client, {"config": {}})

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        assert echo.scopes == []

    def test_requires_an_organization(self, api_client, user, echo):
        api_client.force_authenticate(user=user)
        api_client._start_request_injection()

        response = _post(api_client, {"config": {}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert echo.scopes == []

    def test_org_only_request_needs_global_workspace_access(
        self, api_client, user, organization, echo, monkeypatch
    ):
        monkeypatch.setattr(
            type(user), "has_global_workspace_access", lambda self, org: False
        )
        api_client.force_authenticate(user=user)
        api_client.set_organization(organization)

        response = _post(api_client, {"config": {}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert echo.scopes == []


@pytest.fixture
def deriving_node(node, input_port, output_port, monkeypatch):
    """``node`` with a test handler that derives its ports."""
    monkeypatch.setitem(
        handler_registry._TEMPLATE_HANDLERS, node.node_template.name, _EchoHandler()
    )
    return node


def _port_rows(node) -> list[tuple[Any, ...]]:
    return sorted(
        Port.no_workspace_objects.filter(node=node).values_list(
            "id", "display_name", "direction", "deleted"
        )
    )


@pytest.mark.unit
class TestDerivedPortsAreReadOnly:
    def test_node_patch_with_ports_is_400(
        self, authenticated_client, graph, graph_version, deriving_node
    ):
        before = _port_rows(deriving_node)
        url = reverse(
            "graph-version-node-detail",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": deriving_node.id,
            },
        )

        response = authenticated_client.patch(
            url,
            {
                "name": "Renamed",
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "extra",
                        "direction": "output",
                        "data_schema": {"type": "string"},
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DERIVED_PORTS_MESSAGE in str(response.data)
        assert _port_rows(deriving_node) == before
        deriving_node.refresh_from_db()
        assert deriving_node.name != "Renamed"

    def test_port_patch_is_400(
        self, authenticated_client, graph, graph_version, deriving_node, output_port
    ):
        before = _port_rows(deriving_node)
        url = reverse(
            "graph-version-port-update",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "port_id": output_port.id,
            },
        )

        response = authenticated_client.patch(
            url, {"display_name": "renamed"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DERIVED_PORTS_MESSAGE in str(response.data)
        assert _port_rows(deriving_node) == before
