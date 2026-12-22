"""API view tests for code_execution template visibility, writes and test-run."""

# ruff: noqa: F811

from __future__ import annotations

import errno
import urllib.error
import uuid

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agent_playground.models.choices import NodeType
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.services.engine.utils.code_execution import MAX_INPUT_BYTES
from agent_playground.templates.code_execution import CODE_EXECUTION_TEMPLATE
from agent_playground.tests.code_node_helpers import (  # noqa: F401
    PY_CODE,
    VALID_CONFIG,
    code_off,
    code_on,
    code_template,
    code_writer,
    envelope,
    respond,
    sent,
    urlopen,
)
from agent_playground.throttles import code_test_run_slot
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _node_create_url(graph, version) -> str:
    return reverse(
        "graph-version-node-create",
        kwargs={"pk": graph.id, "version_id": version.id},
    )


def _node_detail_url(graph, version, node_id) -> str:
    return reverse(
        "graph-version-node-detail",
        kwargs={"pk": graph.id, "version_id": version.id, "node_id": node_id},
    )


def _test_run_url(graph, version, node_id) -> str:
    return reverse(
        "graph-version-node-test-run",
        kwargs={"pk": graph.id, "version_id": version.id, "node_id": node_id},
    )


@pytest.mark.django_db
class TestCodeTemplateVisibility:
    def test_list_hides_code_template_when_off(
        self, authenticated_client, code_template, node_template, code_off
    ) -> None:
        response = authenticated_client.get(reverse("node-template-list"))
        assert response.status_code == status.HTTP_200_OK
        names = [t["name"] for t in response.data["result"]["node_templates"]]
        assert names == ["test_template"]

    def test_list_shows_code_template_when_on(
        self, authenticated_client, code_template, node_template, code_on
    ) -> None:
        response = authenticated_client.get(reverse("node-template-list"))
        assert response.status_code == status.HTTP_200_OK
        names = [t["name"] for t in response.data["result"]["node_templates"]]
        assert names == ["code_execution", "test_template"]

    def test_retrieve_hidden_when_off(
        self, authenticated_client, code_template, code_off
    ) -> None:
        url = reverse("node-template-detail", kwargs={"pk": code_template.id})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_when_on(
        self, authenticated_client, code_template, code_on
    ) -> None:
        url = reverse("node-template-detail", kwargs={"pk": code_template.id})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert (
            response.data["result"]["config_schema"]
            == CODE_EXECUTION_TEMPLATE["config_schema"]
        )


@pytest.mark.django_db
class TestCodeNodeWrites:
    def test_create_400_when_off(
        self, authenticated_client, graph, graph_version, code_template, code_off
    ) -> None:
        node_id = str(uuid.uuid4())
        payload = {
            "id": node_id,
            "type": "atomic",
            "name": "Code1",
            "node_template_id": str(code_template.id),
            "config": VALID_CONFIG,
        }
        response = authenticated_client.post(
            _node_create_url(graph, graph_version), payload, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not enabled" in str(response.data)
        assert not Node.no_workspace_objects.filter(id=node_id).exists()

    def test_create_201_when_on(
        self, authenticated_client, graph, graph_version, code_template, code_on
    ) -> None:
        node_id = str(uuid.uuid4())
        payload = {
            "id": node_id,
            "type": "atomic",
            "name": "Code1",
            "node_template_id": str(code_template.id),
            "config": VALID_CONFIG,
            "ports": [
                {
                    "id": str(uuid.uuid4()),
                    "key": "custom",
                    "display_name": "q",
                    "direction": "input",
                }
            ],
        }
        response = authenticated_client.post(
            _node_create_url(graph, graph_version), payload, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED
        result = response.data["result"]
        assert result["config"] == VALID_CONFIG
        port_names = {p["display_name"] for p in result["ports"]}
        assert port_names == {"q", "result"}

    def test_create_rejects_unknown_config_key_when_on(
        self, authenticated_client, graph, graph_version, code_template, code_on
    ) -> None:
        node_id = str(uuid.uuid4())
        payload = {
            "id": node_id,
            "type": "atomic",
            "name": "Code1",
            "node_template_id": str(code_template.id),
            "config": {**VALID_CONFIG, "secrets": {"k": "v"}},
        }
        response = authenticated_client.post(
            _node_create_url(graph, graph_version), payload, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Unknown code node config key 'secrets'" in response.data["message"]

    def test_create_rejects_custom_output_when_on(
        self, authenticated_client, graph, graph_version, code_template, code_on
    ) -> None:
        node_id = str(uuid.uuid4())
        payload = {
            "id": node_id,
            "type": "atomic",
            "name": "Code1",
            "node_template_id": str(code_template.id),
            "config": VALID_CONFIG,
            "ports": [
                {
                    "id": str(uuid.uuid4()),
                    "key": "custom",
                    "display_name": "extra",
                    "direction": "output",
                }
            ],
        }
        response = authenticated_client.post(
            _node_create_url(graph, graph_version), payload, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "one output port" in str(response.data)
        assert not Node.no_workspace_objects.filter(id=node_id).exists()

    def test_patch_400_when_off(
        self, authenticated_client, graph, graph_version, code_template, code_on
    ) -> None:
        node_id = str(uuid.uuid4())
        create_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Code1",
                "node_template_id": str(code_template.id),
                "config": VALID_CONFIG,
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED

        code_on.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node_id),
            {"name": "Renamed"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        node = Node.no_workspace_objects.get(id=node_id)
        assert node.name == "Code1"

    def test_delete_200_when_off(
        self, authenticated_client, graph, graph_version, code_template, code_on
    ) -> None:
        node_id = str(uuid.uuid4())
        create_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": node_id,
                "type": "atomic",
                "name": "Code1",
                "node_template_id": str(code_template.id),
                "config": VALID_CONFIG,
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED
        node = Node.no_workspace_objects.get(id=node_id)

        code_on.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
        response = authenticated_client.delete(
            _node_detail_url(graph, graph_version, node_id)
        )
        assert response.status_code == status.HTTP_200_OK
        node.refresh_from_db()
        assert node.deleted is True

    def test_snapshot_400_when_off(
        self, authenticated_client, graph, graph_version, code_template, code_off
    ) -> None:
        before_count = GraphVersion.no_workspace_objects.filter(graph=graph).count()
        url = reverse("graph-versions", kwargs={"pk": str(graph.id)})
        payload = {
            "nodes": [
                {
                    "id": str(uuid.uuid4()),
                    "type": "atomic",
                    "name": "Code1",
                    "node_template_id": str(code_template.id),
                    "config": VALID_CONFIG,
                }
            ]
        }
        response = authenticated_client.post(url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            GraphVersion.no_workspace_objects.filter(graph=graph).count()
            == before_count
        )


@pytest.mark.django_db
class TestCodeNodeTestRun:
    @pytest.fixture(autouse=True)
    def _writer(self, code_writer):
        cache.clear()
        yield
        cache.clear()

    @pytest.fixture
    def code_node(self, graph_version, code_template) -> Node:
        return Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="Code1",
            config=dict(VALID_CONFIG),
        )

    def test_400_when_off(
        self, authenticated_client, graph, graph_version, code_node, code_off, urlopen
    ) -> None:
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not enabled" in str(response.data)
        urlopen.assert_not_called()

    def test_happy_path(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        respond(urlopen, envelope(value={"sum": 3}, stdout="dbg\n"))
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {"a": 1}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == {
            "ok": True,
            "output": {"sum": 3},
            "error": None,
            "stdout": "dbg\n",
            "stderr": "",
            "execution_time": 0.05,
        }
        assert sent(urlopen)["input_data"] == {"a": 1}
        assert repr(PY_CODE) in sent(urlopen)["code"]

    def test_object_list_and_null_inputs_are_accepted(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        inputs = {"obj": {"k": [1, None]}, "items": [1, "two"], "nothing": None}
        respond(urlopen, envelope(value=None))
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": inputs},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert sent(urlopen)["input_data"] == inputs

    def test_code_failure_is_200_not_ok(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        respond(urlopen, envelope(ok=False, error="ValueError: bad", line=2))
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["ok"] is False
        assert response.data["result"]["error"] == "ValueError: bad (line 2)"

    def test_executor_unreachable_is_503(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        urlopen.side_effect = urllib.error.URLError(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        )
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "Code executor unavailable" in str(response.data)

    def test_missing_code_is_400(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        code_node.config = {}
        code_node.save(skip_validation=True)
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "code is required" in str(response.data)
        urlopen.assert_not_called()

    def test_non_code_node_is_400(
        self, authenticated_client, graph, graph_version, node, code_on, urlopen
    ) -> None:
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "only available for code nodes" in str(response.data)
        urlopen.assert_not_called()

    def test_other_org_graph_is_404(
        self,
        authenticated_client,
        code_template,
        code_on,
        foreign_org_port,
        urlopen,
    ) -> None:
        version = foreign_org_port.node.graph_version
        other_node = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="ForeignCode",
            config=dict(VALID_CONFIG),
        )
        response = authenticated_client.post(
            _test_run_url(version.graph, version, other_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        urlopen.assert_not_called()

    def test_node_from_other_version_is_404(
        self,
        authenticated_client,
        graph,
        graph_version,
        active_graph_version,
        code_template,
        code_on,
        urlopen,
    ) -> None:
        other_node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="OtherVersionCode",
            config=dict(VALID_CONFIG),
        )
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, other_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        urlopen.assert_not_called()

    def test_unknown_body_field_is_400(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}, "code": "x"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        urlopen.assert_not_called()

    def test_inputs_too_large_is_400(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {"q": "x" * MAX_INPUT_BYTES}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Inputs too large" in str(response.data)
        urlopen.assert_not_called()

    def test_unexpected_error_is_500(
        self,
        authenticated_client,
        graph,
        graph_version,
        code_node,
        code_on,
        urlopen,
        monkeypatch,
    ) -> None:
        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("agent_playground.views.code_execution.run_code", boom)
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "Failed to test-run node." in str(response.data)
        assert "boom" not in str(response.data)
        urlopen.assert_not_called()


@pytest.mark.django_db
class TestCodeNodeTestRunLimits:
    @pytest.fixture(autouse=True)
    def _fresh_limits(self, code_writer):
        cache.clear()
        yield
        cache.clear()

    @pytest.fixture
    def code_node(self, graph_version, code_template) -> Node:
        return Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="Code1",
            config=dict(VALID_CONFIG),
        )

    def _post(self, client, graph, graph_version, code_node):
        return client.post(
            _test_run_url(graph, graph_version, code_node.id),
            {"inputs": {}},
            format="json",
        )

    def test_viewer_is_refused_without_running(
        self,
        authenticated_client,
        graph,
        graph_version,
        code_node,
        code_on,
        urlopen,
        user,
        workspace,
    ) -> None:
        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            level=Level.VIEWER, role=OrganizationRoles.MEMBER_VIEW_ONLY
        )
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=workspace
        ).update(level=Level.WORKSPACE_VIEWER, role=OrganizationRoles.WORKSPACE_VIEWER)
        user.organization_role = OrganizationRoles.MEMBER_VIEW_ONLY
        user.save(update_fields=["organization_role"])
        user.refresh_from_db()
        assert not user.can_write_to_workspace(workspace)

        response = self._post(authenticated_client, graph, graph_version, code_node)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        urlopen.assert_not_called()

    def test_user_rate_limit_refuses_with_429(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        code_on.CODE_NODE_TEST_RUN_USER_THROTTLE_RATE = "1/min"
        respond(urlopen, envelope(value=1))
        first = self._post(authenticated_client, graph, graph_version, code_node)
        second = self._post(authenticated_client, graph, graph_version, code_node)

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert "You have run many code tests" in str(second.data)
        assert second["Retry-After"]
        assert urlopen.call_count == 1

    def test_organization_rate_limit_refuses_with_429(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        code_on.CODE_NODE_TEST_RUN_ORG_THROTTLE_RATE = "1/min"
        respond(urlopen, envelope(value=1))
        self._post(authenticated_client, graph, graph_version, code_node)
        second = self._post(authenticated_client, graph, graph_version, code_node)

        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert "Your organization has run many code tests" in str(second.data)
        assert urlopen.call_count == 1

    def test_busy_organization_is_refused_with_429(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        code_on.CODE_NODE_TEST_RUN_ORG_CONCURRENCY = 1
        with code_test_run_slot(str(graph.organization_id)):
            response = self._post(authenticated_client, graph, graph_version, code_node)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert "already has the most code test runs" in str(response.data)
        assert response["Retry-After"] == "5"
        urlopen.assert_not_called()

    def test_another_organizations_runs_do_not_count(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        code_on.CODE_NODE_TEST_RUN_ORG_CONCURRENCY = 1
        respond(urlopen, envelope(value=1))
        with code_test_run_slot(str(uuid.uuid4())):
            response = self._post(authenticated_client, graph, graph_version, code_node)
        assert response.status_code == status.HTTP_200_OK

    def test_slot_is_released_after_a_run(
        self, authenticated_client, graph, graph_version, code_node, code_on, urlopen
    ) -> None:
        code_on.CODE_NODE_TEST_RUN_ORG_CONCURRENCY = 1
        respond(urlopen, envelope(ok=False, error="ValueError: x"))
        first = self._post(authenticated_client, graph, graph_version, code_node)
        second = self._post(authenticated_client, graph, graph_version, code_node)
        assert first.status_code == second.status_code == status.HTTP_200_OK
        assert urlopen.call_count == 2

    def test_slot_store_down_refuses_with_503(
        self,
        authenticated_client,
        graph,
        graph_version,
        code_node,
        code_on,
        urlopen,
        monkeypatch,
    ) -> None:
        def down(*args, **kwargs):
            raise ConnectionError("cache down")

        monkeypatch.setattr("agent_playground.throttles.cache.add", down)
        response = self._post(authenticated_client, graph, graph_version, code_node)
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        urlopen.assert_not_called()


@pytest.mark.django_db
class TestCodeNodeOrganizationSwitch:
    @pytest.fixture(autouse=True)
    def _writer(self, code_writer):
        cache.clear()
        yield
        cache.clear()

    @pytest.fixture
    def other_org_only(self, code_on):
        code_on.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({str(uuid.uuid4())})
        return code_on

    def test_test_run_is_400_for_an_organization_not_listed(
        self,
        authenticated_client,
        graph,
        graph_version,
        code_template,
        other_org_only,
        urlopen,
    ) -> None:
        node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="Code1",
            config=dict(VALID_CONFIG),
        )
        response = authenticated_client.post(
            _test_run_url(graph, graph_version, node.id),
            {"inputs": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not enabled" in str(response.data)
        urlopen.assert_not_called()

    def test_template_hidden_for_an_organization_not_listed(
        self, authenticated_client, code_template, node_template, other_org_only
    ) -> None:
        response = authenticated_client.get(reverse("node-template-list"))
        names = [t["name"] for t in response.data["result"]["node_templates"]]
        assert names == ["test_template"]
        detail = authenticated_client.get(
            reverse("node-template-detail", kwargs={"pk": code_template.id})
        )
        assert detail.status_code == status.HTTP_404_NOT_FOUND

    def test_create_is_400_for_an_organization_not_listed(
        self, authenticated_client, graph, graph_version, code_template, other_org_only
    ) -> None:
        response = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": str(uuid.uuid4()),
                "type": "atomic",
                "name": "Code1",
                "node_template_id": str(code_template.id),
                "config": VALID_CONFIG,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Node.no_workspace_objects.filter(
            graph_version=graph_version
        ).exists()

    def test_listed_organization_can_create(
        self, authenticated_client, graph, graph_version, code_template, code_on
    ) -> None:
        code_on.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset(
            {str(graph.organization_id)}
        )
        response = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": str(uuid.uuid4()),
                "type": "atomic",
                "name": "Code1",
                "node_template_id": str(code_template.id),
                "config": VALID_CONFIG,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED


@pytest.mark.django_db
def test_generic_node_test_endpoint_does_not_run_code(
    authenticated_client, graph, graph_version, code_template, code_on, urlopen
) -> None:
    node = Node.no_workspace_objects.create(
        graph_version=graph_version,
        node_template=code_template,
        type=NodeType.ATOMIC,
        name="Code1",
        config=dict(VALID_CONFIG),
    )
    response = authenticated_client.post(
        reverse(
            "graph-version-node-test",
            kwargs={
                "pk": str(graph.id),
                "version_id": str(graph_version.id),
                "node_id": str(node.id),
            },
        ),
        {"inputs": {}},
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "code test run" in str(response.data)
    urlopen.assert_not_called()
