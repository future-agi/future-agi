"""Tests for http_request node creation and config updates.

Covers the three write paths that store a node config: granular create,
granular update and the version snapshot replace.
"""

import uuid
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.node import Node
from agent_playground.models.node_execution import NodeExecution
from agent_playground.models.node_template import NodeTemplate
from agent_playground.models.port import Port
from agent_playground.services.engine import (
    GraphAnalyzer,
    collect_graph_outputs,
    collect_node_inputs,
    route_node_outputs,
)
from agent_playground.services.engine.runners import http_request as runner_module
from agent_playground.services.engine.runners.http_request import HttpRequestRunner
from agent_playground.services.http_request_config import (
    extract_http_variables as _extract_http_variables,
)
from agent_playground.services.http_request_config import (
    validate_http_request_config,
)
from agent_playground.services.node_crud import create_node, update_node
from agent_playground.templates.http_request import HTTP_REQUEST_TEMPLATE
from agent_playground.utils.version_content import update_version_content
from tfc.utils.ssrf_guard import SsrfResponse

_SAFE_FETCH = "agent_playground.services.engine.runners.http_request.safe_fetch"

# What the runner returns for the fetch stubbed in TestHttpOutputPortSchema.
_FETCHED_RESPONSE = {
    "status_code": 200,
    "headers": {"Content-Type": "application/json"},
    "body": {"name": "Ada"},
}


@pytest.fixture
def http_template(db):
    return NodeTemplate.no_workspace_objects.create(
        name=HTTP_REQUEST_TEMPLATE["name"],
        display_name=HTTP_REQUEST_TEMPLATE["display_name"],
        description=HTTP_REQUEST_TEMPLATE["description"],
        icon=HTTP_REQUEST_TEMPLATE["icon"],
        categories=HTTP_REQUEST_TEMPLATE["categories"],
        input_definition=HTTP_REQUEST_TEMPLATE["input_definition"],
        output_definition=HTTP_REQUEST_TEMPLATE["output_definition"],
        input_mode=HTTP_REQUEST_TEMPLATE["input_mode"],
        output_mode=HTTP_REQUEST_TEMPLATE["output_mode"],
        config_schema=HTTP_REQUEST_TEMPLATE["config_schema"],
    )


def _http_data(**overrides):
    data = {
        "id": uuid.uuid4(),
        "type": NodeType.ATOMIC,
        "name": "Fetch User",
        "config": {
            "method": "GET",
            "url": "https://api.example.com/users/{{user_id}}",
            "headers": {"X-Token": "{{token}}"},
        },
    }
    data.update(overrides)
    return data


def _text_port():
    """A response port declared as text, as a client may send it."""
    return {
        "id": uuid.uuid4(),
        "key": "response",
        "display_name": "response_1",
        "direction": PortDirection.OUTPUT,
        "data_schema": {"type": "string"},
    }


def _runner_answer():
    """The value the real runner puts on the response port."""
    url = "https://api.example.com/users/1"
    with patch.object(runner_module, "safe_fetch") as fetch:
        fetch.return_value = SsrfResponse(
            200, {"Content-Type": "application/json"}, b'{"name": "Ada"}', url
        )
        outputs = runner_module.HttpRequestRunner().run(
            {"method": "GET", "url": url}, {}, {}
        )
    return outputs["response"]


# The node is added before its URL is typed, so a draft accepts this.
_FRESH_NODE_CONFIG = {
    "method": "GET",
    "url": "",
    "headers": {},
    "body": None,
    "auth": {"type": "none"},
    "timeout": 30,
    "retries": 0,
}

_OUT_OF_BOUNDS_CONFIGS = [
    {"method": "GET", "url": "https://api.example.com", "retries": 100000},
    {"method": "GET", "url": "https://api.example.com", "retries": -1},
    {"method": "GET", "url": "https://api.example.com", "timeout": 0},
    {"method": "GET", "url": "https://api.example.com", "timeout": 100000},
    {"method": "GET", "url": "https://api.example.com", "timeout": "30"},
    {"method": "TRACE", "url": "https://api.example.com"},
    {"method": "GET", "url": "https://api.example.com", "unknown": 1},
]

_LITERAL_CREDENTIAL_CONFIGS = [
    {
        "method": "GET",
        "url": "https://api.example.com",
        "auth": {"type": "bearer", "token": "sk-literal"},
    },
    {
        "method": "GET",
        "url": "https://api.example.com",
        "auth": {"type": "basic", "username": "admin", "password": "hunter2"},
    },
    {
        "method": "GET",
        "url": "https://api.example.com",
        "headers": {"Authorization": "Bearer sk-literal"},
    },
    {
        "method": "GET",
        "url": "https://api.example.com",
        "headers": {"x-api-key": "prefix-{{key}}"},
    },
]


@pytest.mark.unit
class TestValidateHttpRequestConfig:
    def test_fresh_node_config_is_a_valid_draft(self):
        validate_http_request_config(_FRESH_NODE_CONFIG, complete=False)

    def test_fresh_node_config_is_not_runnable(self):
        with pytest.raises(ValidationError):
            validate_http_request_config(_FRESH_NODE_CONFIG, complete=True)

    def test_empty_config_is_a_valid_draft(self):
        validate_http_request_config({}, complete=False)

    @pytest.mark.parametrize("config", _OUT_OF_BOUNDS_CONFIGS)
    def test_out_of_bounds_rejected_even_on_draft(self, config):
        with pytest.raises(ValidationError):
            validate_http_request_config(config, complete=False)

    @pytest.mark.parametrize("config", _LITERAL_CREDENTIAL_CONFIGS)
    def test_literal_credentials_rejected(self, config):
        with pytest.raises(ValidationError, match="Credentials are not stored"):
            validate_http_request_config(config, complete=False)

    def test_credential_references_accepted(self):
        validate_http_request_config(
            {
                "method": "GET",
                "url": "https://api.example.com",
                "headers": {"Authorization": "{{auth_header}}", "Accept": "x"},
                "auth": {
                    "type": "basic",
                    "username": "admin",
                    "password": "{{ password }}",
                },
            },
            complete=True,
        )

    def test_non_object_rejected(self):
        with pytest.raises(ValidationError):
            validate_http_request_config(["GET"], complete=False)


@pytest.mark.unit
class TestExtractHttpVariables:
    def test_extracts_from_url_and_headers(self):
        config = {
            "url": "https://x.example.com/{{a}}",
            "headers": {"H": "{{b}}"},
        }
        assert _extract_http_variables(config) == ["a", "b"]

    def test_dedupes_and_preserves_order(self):
        config = {"url": "{{a}}/{{b}}/{{a}}"}
        assert _extract_http_variables(config) == ["a", "b"]

    def test_extracts_from_nested_body(self):
        config = {"body": {"outer": {"inner": "{{deep}}", "list": ["{{item}}"]}}}
        assert _extract_http_variables(config) == ["deep", "item"]

    def test_extracts_from_auth_fields(self):
        config = {"auth": {"type": "bearer", "token": "{{secret}}"}}
        assert _extract_http_variables(config) == ["secret"]

    def test_empty_config_no_variables(self):
        assert _extract_http_variables({}) == []


@pytest.mark.integration
class TestCreateHttpNode:
    def test_create_stores_config(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id)
        node, nc = create_node(graph_version, data, user, organization, workspace)

        assert node.config["method"] == "GET"
        assert node.config["url"] == "https://api.example.com/users/{{user_id}}"
        assert nc is None

    def test_create_builds_input_ports_from_variables(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)

        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT, deleted=False
        )
        names = sorted(p.display_name for p in input_ports)
        assert names == ["token", "user_id"]
        assert all(p.key == "custom" for p in input_ports)

    def test_create_builds_response_output_port(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)

        output_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.OUTPUT, deleted=False
        )
        assert [p.key for p in output_ports] == ["response"]
        assert output_ports[0].data_schema == {"type": "object"}

    def test_response_port_accepts_the_runner_answer_whatever_type_was_sent(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id, ports=[_text_port()])
        node, _ = create_node(graph_version, data, user, organization, workspace)

        port = Port.no_workspace_objects.get(node=node, direction=PortDirection.OUTPUT)
        assert (port.key, port.display_name) == ("response", "response_1")
        assert port.data_schema == {"type": "object"}
        answer = ExecutionData(port=port, payload=_runner_answer())
        assert answer.validate_payload() == (True, None)

    def test_create_does_not_create_prompt_template_node(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        from agent_playground.models.prompt_template_node import PromptTemplateNode

        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)

        assert not PromptTemplateNode.no_workspace_objects.filter(node=node).exists()

    def test_create_with_body_variables(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(
            node_template_id=http_template.id,
            config={
                "method": "POST",
                "url": "https://api.example.com/items",
                "body": {"name": "{{item_name}}", "qty": "{{qty}}"},
            },
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)

        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT, deleted=False
        )
        assert sorted(p.display_name for p in input_ports) == ["item_name", "qty"]


@pytest.mark.integration
class TestUpdateHttpNodeConfig:
    def _create(self, graph_version, http_template, user, organization, workspace):
        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)
        return node

    def test_update_config_persists(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        node = self._create(graph_version, http_template, user, organization, workspace)
        new_config = {"method": "POST", "url": "https://api.example.com/v2"}

        updated = update_node(
            node=node,
            data={"config": new_config},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        assert updated.config == new_config

    def test_update_config_reconciles_ports_add(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        node = self._create(graph_version, http_template, user, organization, workspace)

        update_node(
            node=node,
            data={
                "config": {
                    "method": "GET",
                    "url": "https://api.example.com/{{user_id}}/{{region}}",
                }
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT, deleted=False
        )
        assert sorted(p.display_name for p in input_ports) == ["region", "user_id"]

    def test_update_config_reconciles_ports_remove_and_cascades_edges(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        node = self._create(graph_version, http_template, user, organization, workspace)

        token_port = Port.no_workspace_objects.get(
            node=node, display_name="token", direction=PortDirection.INPUT
        )

        update_node(
            node=node,
            data={"config": {"method": "GET", "url": "https://api.example.com/static"}},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        token_port.refresh_from_db()
        assert token_port.deleted is True

        remaining = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT, deleted=False
        )
        assert list(remaining) == []

    def test_update_without_config_leaves_ports_untouched(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        node = self._create(graph_version, http_template, user, organization, workspace)

        update_node(
            node=node,
            data={"name": "Renamed"},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT, deleted=False
        )
        assert sorted(p.display_name for p in input_ports) == ["token", "user_id"]


@pytest.mark.integration
class TestHttpConfigValidatedOnEveryWritePath:
    @pytest.mark.parametrize("config", _OUT_OF_BOUNDS_CONFIGS)
    def test_create_rejects_out_of_bounds(
        self, db, graph_version, http_template, user, organization, workspace, config
    ):
        data = _http_data(node_template_id=http_template.id, config=config)
        with pytest.raises(ValidationError):
            create_node(graph_version, data, user, organization, workspace)
        assert not Node.no_workspace_objects.filter(id=data["id"]).exists()

    def test_create_accepts_fresh_node_config(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(
            node_template_id=http_template.id, config=dict(_FRESH_NODE_CONFIG)
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)
        assert node.config == _FRESH_NODE_CONFIG

    @pytest.mark.parametrize("config", _LITERAL_CREDENTIAL_CONFIGS)
    def test_create_rejects_literal_credentials(
        self, db, graph_version, http_template, user, organization, workspace, config
    ):
        data = _http_data(node_template_id=http_template.id, config=config)
        with pytest.raises(ValidationError):
            create_node(graph_version, data, user, organization, workspace)

    @pytest.mark.parametrize("config", _OUT_OF_BOUNDS_CONFIGS)
    def test_update_rejects_out_of_bounds(
        self, db, graph_version, http_template, user, organization, workspace, config
    ):
        node, _ = create_node(
            graph_version,
            _http_data(node_template_id=http_template.id),
            user,
            organization,
            workspace,
        )
        before = dict(node.config)
        with pytest.raises(ValidationError):
            update_node(
                node=node,
                data={"config": config},
                user=user,
                organization=organization,
                workspace=workspace,
            )
        node.refresh_from_db()
        assert node.config == before

    def test_update_config_persists_without_http_bounds_for_other_node_types(
        self, db, graph_version, node_template, user, organization, workspace
    ):
        """Other templates store config under their own schema, not http bounds."""
        node, _ = create_node(
            graph_version,
            {
                "id": uuid.uuid4(),
                "type": NodeType.ATOMIC,
                "name": "Other",
                "node_template_id": node_template.id,
            },
            user,
            organization,
            workspace,
        )
        update_node(
            node=node,
            data={"config": {"retries": 100000}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        node.refresh_from_db()
        assert node.config == {"retries": 100000}

    def _snapshot_node(self, http_template, config):
        return {
            "id": uuid.uuid4(),
            "type": NodeType.ATOMIC,
            "name": "fetch_user",
            "node_template_id": http_template.id,
            "config": config,
            "ports": [],
        }

    @pytest.mark.parametrize("config", _OUT_OF_BOUNDS_CONFIGS)
    def test_version_snapshot_rejects_out_of_bounds(
        self,
        db,
        graph,
        graph_version,
        http_template,
        user,
        organization,
        workspace,
        config,
    ):
        with pytest.raises(ValidationError):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=[self._snapshot_node(http_template, config)],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_version_snapshot_creates_ports_from_config(
        self, db, graph, graph_version, http_template, user, organization, workspace
    ):
        node_data = self._snapshot_node(
            http_template,
            {
                "method": "GET",
                "url": "https://api.example.com/users/{{user_id}}",
                "headers": {"Authorization": "{{auth_header}}"},
            },
        )
        node_data["ports"] = [
            {
                "key": "response",
                "display_name": "response",
                "direction": PortDirection.OUTPUT,
                "data_schema": {},
            }
        ]
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=[node_data],
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            user=user,
            organization=organization,
            workspace=workspace,
        )
        node = Node.no_workspace_objects.get(id=node_data["id"])
        ports = Port.no_workspace_objects.filter(node=node, deleted=False)
        assert sorted((p.direction, p.display_name) for p in ports) == [
            (PortDirection.INPUT, "auth_header"),
            (PortDirection.INPUT, "user_id"),
            (PortDirection.OUTPUT, "response"),
        ]

    def test_version_snapshot_stores_an_object_response_port(
        self, db, graph, graph_version, http_template, user, organization, workspace
    ):
        node_data = self._snapshot_node(
            http_template, {"method": "GET", "url": "https://api.example.com/users/1"}
        )
        node_data["ports"] = [_text_port()]
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=[node_data],
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            user=user,
            organization=organization,
            workspace=workspace,
        )
        port = Port.no_workspace_objects.get(
            node_id=node_data["id"], direction=PortDirection.OUTPUT
        )
        assert port.data_schema == {"type": "object"}
        answer = ExecutionData(port=port, payload=_runner_answer())
        assert answer.validate_payload() == (True, None)


@pytest.mark.integration
class TestHttpOutputPortSchema:
    """The handler owns the output schema; the client only names the port."""

    output_schema = {"type": "object"}

    def _string_port(self, **overrides):
        port = {
            "id": uuid.uuid4(),
            "key": "response",
            "display_name": "response_1",
            "direction": PortDirection.OUTPUT,
            "data_schema": {"type": "string"},
        }
        port.update(overrides)
        return port

    def _output_port(self, node_id):
        return Port.no_workspace_objects.get(
            node_id=node_id, direction=PortDirection.OUTPUT
        )

    def _store_string_schema(self, port):
        Port.no_workspace_objects.filter(id=port.id).update(
            data_schema={"type": "string"}
        )

    def _downstream_data(self, http_template, source):
        return _http_data(
            name="next_call",
            node_template_id=http_template.id,
            source_node_id=source.id,
            config={
                "method": "POST",
                "url": "https://api.example.com/items",
                "body": "{{fetch_user.response_1}}",
            },
        )

    def test_create_uses_output_schema(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        port = self._string_port()
        data = _http_data(node_template_id=http_template.id, ports=[port])
        node, _ = create_node(graph_version, data, user, organization, workspace)

        stored = self._output_port(node.id)
        assert stored.id == port["id"]
        assert stored.key == "response"
        assert stored.display_name == "response_1"
        assert stored.data_schema == self.output_schema

    def test_create_ignores_client_input_ports(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        client_input = self._string_port(
            key="custom", display_name="user_id", direction=PortDirection.INPUT
        )
        data = _http_data(
            node_template_id=http_template.id,
            ports=[client_input, self._string_port()],
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)

        names = Port.no_workspace_objects.filter(node=node).values_list(
            "display_name", flat=True
        )
        assert sorted(names) == ["response_1", "token", "user_id"]

    def test_create_rejects_unknown_output_key(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(
            node_template_id=http_template.id, ports=[self._string_port(key="body")]
        )
        with pytest.raises(ValidationError, match="strict-mode output"):
            create_node(graph_version, data, user, organization, workspace)
        assert not Node.no_workspace_objects.filter(id=data["id"]).exists()

    def test_version_snapshot_uses_output_schema_and_a_new_port_id(
        self, db, graph, graph_version, http_template, user, organization, workspace
    ):
        """A snapshot recreates every port, so it never reuses a client port id."""
        port = self._string_port()
        saved = _http_data(
            name="fetch_user", node_template_id=http_template.id, ports=[port]
        )
        create_node(graph_version, saved, user, organization, workspace)

        data = {**saved, "id": uuid.uuid4()}
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=[data],
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        stored = self._output_port(data["id"])
        assert stored.id != port["id"]
        assert Port.all_objects.get(id=port["id"]).deleted is True
        assert stored.display_name == "response_1"
        assert stored.data_schema == self.output_schema

    def test_config_update_restores_output_schema_and_keeps_edges(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(
            name="fetch_user",
            node_template_id=http_template.id,
            ports=[self._string_port()],
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)
        create_node(
            graph_version,
            self._downstream_data(http_template, node),
            user,
            organization,
            workspace,
        )
        port = self._output_port(node.id)
        self._store_string_schema(port)

        update_node(
            node=node,
            data={"config": {"method": "GET", "url": "https://api.example.com/v2"}},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        stored = self._output_port(node.id)
        assert stored.id == port.id
        assert stored.display_name == "response_1"
        assert stored.data_schema == self.output_schema
        assert Edge.no_workspace_objects.filter(source_port=port).count() == 1

    @pytest.mark.parametrize("with_config", [False, True])
    @pytest.mark.parametrize("sent", ["same_id", "new_id", "no_ports"])
    def test_ports_update_keeps_the_port_and_its_edge(
        self,
        db,
        graph_version,
        http_template,
        user,
        organization,
        workspace,
        sent,
        with_config,
    ):
        data = _http_data(
            name="fetch_user",
            node_template_id=http_template.id,
            ports=[self._string_port()],
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)
        create_node(
            graph_version,
            self._downstream_data(http_template, node),
            user,
            organization,
            workspace,
        )
        port = self._output_port(node.id)
        self._store_string_schema(port)
        edge = Edge.no_workspace_objects.get(source_port=port)

        name, ports = {
            "same_id": (
                "user_record",
                [self._string_port(id=port.id, display_name="user_record")],
            ),
            "new_id": ("user_record", [self._string_port(display_name="user_record")]),
            "no_ports": ("response_1", []),
        }[sent]
        update = {"ports": ports}
        if with_config:
            update["config"] = {"method": "GET", "url": "https://api.example.com/v2"}
        update_node(
            node=node,
            data=update,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        # all_objects also returns deleted rows: nothing was replaced.
        stored = Port.all_objects.get(node=node, direction=PortDirection.OUTPUT)
        assert stored.id == port.id
        assert stored.deleted is False
        assert stored.key == "response"
        assert stored.display_name == name
        assert stored.data_schema == self.output_schema
        kept = Edge.all_objects.get(source_port=port)
        assert kept.id == edge.id
        assert kept.deleted is False
        assert kept.target_port_id == edge.target_port_id

    def test_ports_update_creates_the_port_when_none_is_stored(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)
        self._output_port(node.id).delete()

        port = self._string_port()
        update_node(
            node=node,
            data={"ports": [port]},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        stored = self._output_port(node.id)
        assert stored.id == port["id"]
        assert stored.display_name == "response_1"
        assert stored.data_schema == self.output_schema

    def test_ports_update_moves_an_older_port_to_the_template_key(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)
        port = self._output_port(node.id)
        Port.no_workspace_objects.filter(id=port.id).update(
            key="custom", display_name="response_1"
        )
        extra = Port(
            node=node,
            key="custom",
            display_name="extra",
            direction=PortDirection.OUTPUT,
        )
        extra.save(skip_validation=True)

        update_node(
            node=node,
            data={"ports": [self._string_port()]},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        stored = self._output_port(node.id)
        assert stored.id == port.id
        assert stored.key == "response"
        assert stored.display_name == "response_1"
        assert Port.all_objects.get(id=extra.id).deleted is True

    def test_ports_update_rejects_unknown_output_key(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(node_template_id=http_template.id)
        node, _ = create_node(graph_version, data, user, organization, workspace)
        port = self._output_port(node.id)

        with pytest.raises(ValidationError, match="strict-mode output"):
            update_node(
                node=node,
                data={"ports": [self._string_port(key="body")]},
                user=user,
                organization=organization,
                workspace=workspace,
            )

        assert self._output_port(node.id).id == port.id

    def _run_node(self, node, graph_version):
        """Run the node on a stubbed fetch and route what the runner returns."""
        graph_execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.RUNNING,
            input_payload={},
        )
        node_execution = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution,
            node=node,
            status=NodeExecutionStatus.SUCCESS,
        )
        with patch(_SAFE_FETCH) as fetch:
            fetch.return_value = SsrfResponse(
                200,
                {"Content-Type": "application/json"},
                b'{"name": "Ada"}',
                "https://api.example.com",
            )
            outputs = HttpRequestRunner().run(
                node.config, {"user_id": "7", "token": "t"}, {}
            )
        topology = GraphAnalyzer.analyze(graph_version.id)
        routed = route_node_outputs(node.id, node_execution, topology, outputs)
        return graph_execution, topology, routed

    def test_response_is_the_output_of_a_run(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(
            node_template_id=http_template.id, ports=[self._string_port()]
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)

        graph_execution, topology, routed = self._run_node(node, graph_version)

        assert routed.all_valid is True
        assert collect_graph_outputs(graph_execution.id, topology) == {
            "response": _FETCHED_RESPONSE
        }

    def test_response_reaches_the_next_node(
        self, db, graph_version, http_template, user, organization, workspace
    ):
        data = _http_data(
            name="fetch_user",
            node_template_id=http_template.id,
            ports=[self._string_port()],
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)
        next_node, _ = create_node(
            graph_version,
            self._downstream_data(http_template, node),
            user,
            organization,
            workspace,
        )

        graph_execution, topology, _ = self._run_node(node, graph_version)

        inputs = collect_node_inputs(next_node.id, graph_execution.id, topology)
        assert inputs == {"fetch_user.response_1": _FETCHED_RESPONSE}


@pytest.mark.integration
class TestHttpConfigValidatedOverApi:
    def _create_url(self, graph, version):
        return reverse(
            "graph-version-node-create",
            kwargs={"pk": graph.id, "version_id": version.id},
        )

    def _detail_url(self, graph, version, node_id):
        return reverse(
            "graph-version-node-detail",
            kwargs={"pk": graph.id, "version_id": version.id, "node_id": node_id},
        )

    def test_post_rejects_huge_retries(
        self, authenticated_client, graph, graph_version, http_template
    ):
        payload = {
            "id": str(uuid.uuid4()),
            "type": "atomic",
            "name": "fetch_user",
            "node_template_id": str(http_template.id),
            "config": {
                "method": "GET",
                "url": "https://api.example.com",
                "retries": 100000,
            },
        }
        response = authenticated_client.post(
            self._create_url(graph, graph_version), payload, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Node.no_workspace_objects.filter(id=payload["id"]).exists()

    def test_post_then_patch_round_trip(
        self, authenticated_client, graph, graph_version, http_template
    ):
        node_id = str(uuid.uuid4())
        payload = {
            "id": node_id,
            "type": "atomic",
            "name": "fetch_user",
            "node_template_id": str(http_template.id),
            "config": dict(_FRESH_NODE_CONFIG),
        }
        response = authenticated_client.post(
            self._create_url(graph, graph_version), payload, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED, response.data

        new_config = {
            "method": "POST",
            "url": "https://api.example.com/users/{{user_id}}",
            "auth": {"type": "bearer", "token": "{{api_token}}"},
            "timeout": 10,
            "retries": 0,
        }
        response = authenticated_client.patch(
            self._detail_url(graph, graph_version, node_id),
            {"config": new_config},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["config"] == new_config
        assert response.data["result"]["node_template_name"] == "http_request"

        response = authenticated_client.patch(
            self._detail_url(graph, graph_version, node_id),
            {"config": {**new_config, "retries": 100000}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Node.no_workspace_objects.get(id=node_id).config == new_config

    def test_patch_rejects_literal_token(
        self, authenticated_client, graph, graph_version, http_template
    ):
        node_id = str(uuid.uuid4())
        authenticated_client.post(
            self._create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "fetch_user",
                "node_template_id": str(http_template.id),
                "config": dict(_FRESH_NODE_CONFIG),
            },
            format="json",
        )
        response = authenticated_client.patch(
            self._detail_url(graph, graph_version, node_id),
            {
                "config": {
                    "method": "GET",
                    "url": "https://api.example.com",
                    "auth": {"type": "bearer", "token": "sk-literal"},
                }
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "sk-literal" not in str(response.data)
