import uuid

import pytest
from django.urls import resolve
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import (
    _is_annotation_queue_role_scoped_write_path,
    _is_workspace_write,
)
from accounts.models.user import OrgApiKey
from accounts.tests.test_rbac_regressions import _make_workspace_user, _viewer_client
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.views.transport import MCPToolCallView
from model_hub.models.run_prompt import PromptTemplate
from simulate.models import AgentDefinition
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

TOOL_CALL_URL = "/mcp/internal/tool-call/"
FIXED_ID = "00000000-0000-4000-8000-000000000001"
OTHER_FIXED_ID = "00000000-0000-4000-8000-000000000002"
FIXED_HEX_ID = "00000000000040008000000000000003"


def _viewer_api_key_client(organization, workspace):
    """Create a real Workspace Viewer OrgApiKey client matching stdio proxy auth."""
    viewer = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="mcp-viewer-key",
    )
    key = OrgApiKey.objects.create(
        name=f"viewer-mcp-{uuid.uuid4().hex[:8]}",
        type="mcp",
        user=viewer,
        api_key=f"viewer-key-{uuid.uuid4().hex}",
        secret_key=f"viewer-secret-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )
    return client


def _concrete_tool_path(tool) -> str:
    path = tool.request["path"]
    properties = tool.input_schema.get("properties", {})
    for field in tool.request.get("parameters", {}).get("path", []):
        # A path parameter is filled by the type its tool declares, so an
        # integer route segment (<int:...>) gets a number, not a UUID.
        if properties.get(field, {}).get("type") == "integer":
            value = "1"
        elif field == "edit_id":
            value = FIXED_HEX_ID
        elif field == "piece":
            value = "environment"
        elif field == "label":
            value = "production"
        elif field == "actor_id":
            value = "caller"
        elif field in {"key", "scenario_key"}:
            value = "refund-flow"
        else:
            value = FIXED_ID
        path = path.replace("{" + field + "}", value)
    return str(path)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tool_name",
    ["list_harness_environments", "list_datasets", "list_eval_templates"],
)
def test_viewer_api_key_runs_read_only_tools_through_tool_call_transport(
    organization, workspace, tool_name
):
    client = _viewer_api_key_client(organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": tool_name, "params": {}},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert response.data["status"] is True
    assert response.data["result"]["is_error"] is False
    assert isinstance(response.data["result"]["data"], dict)


@pytest.mark.django_db
def test_viewer_jwt_runs_list_harness_environments_through_tool_call_transport(
    organization, workspace
):
    client = _viewer_client(organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": "list_harness_environments", "params": {}},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert response.data["status"] is True
    assert "results" in response.data["result"]["data"]


@pytest.mark.django_db
def test_viewer_api_key_simulate_rename_returns_viewer_read_only(
    organization, workspace
):
    agent = AgentDefinition.objects.create(
        agent_name="Original agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    client = _viewer_api_key_client(organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {
            "tool_name": "update_agent",
            "params": {
                "agent_id": str(agent.id),
                "agent_name": "Renamed by viewer",
            },
        },
        format="json",
    )

    assert response.status_code == 403, response.data
    assert response.data["status"] is False
    assert response.data["code"] == "viewer_read_only"
    assert response.data["message"] == (
        "Viewers can't edit an agent. Ask a workspace admin for the Member role."
    )
    refreshed = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert refreshed.agent_name == "Original agent"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tool_name", "params", "expected_action"),
    [
        ("cancel_environment_build", {"id": FIXED_ID}, "cancel a build"),
        (
            "delete_environment_actor",
            {"id": FIXED_ID, "actor_id": "caller"},
            "change actors",
        ),
    ],
    ids=["cancel-environment-build", "delete-environment-actor"],
)
def test_viewer_api_key_simulate_writes_return_viewer_read_only(
    organization, workspace, tool_name, params, expected_action
):
    client = _viewer_api_key_client(organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": tool_name, "params": params},
        format="json",
    )

    assert response.status_code == 403, response.data
    assert response.data["status"] is False
    assert response.data["code"] == "viewer_read_only"
    assert expected_action in response.data["message"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tool_name", "params"),
    [
        ("create_prompt_template", {"name": "Viewer prompt write"}),
        (
            "rename_dataset_column",
            {
                "dataset_id": FIXED_ID,
                "column_id": OTHER_FIXED_ID,
                "new_column_name": "Renamed by viewer",
            },
        ),
    ],
    ids=["create-prompt-template", "rename-dataset-column"],
)
def test_viewer_api_key_non_simulate_writes_denied_by_inner_executor(
    organization, workspace, tool_name, params
):
    client = _viewer_api_key_client(organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": tool_name, "params": params},
        format="json",
    )

    assert response.status_code == 403, response.data
    assert response.data["status"] is False
    assert response.data["code"] == "permission_denied"
    assert not PromptTemplate.no_workspace_objects.filter(
        name="Viewer prompt write"
    ).exists()
    # The request passed the outer transport route and was denied inside the
    # executor, so transport usage recording observed the error.
    usage_count = MCPUsageRecord.objects.filter(
        organization=organization,
        tool_name=tool_name,
        response_status="error",
    ).count()
    assert usage_count == 1


def test_every_non_readonly_mcp_tool_reaches_inner_write_check():
    assert getattr(MCPToolCallView.post, "_read_query_post", False) is True
    assert getattr(MCPToolCallView.post, "_workspace_write_exempt_when", None) is None

    factory = APIRequestFactory()
    manifest_registry = GeneratedToolRegistry.from_manifest()
    unguarded: list[str] = []
    checked = 0

    for tool in manifest_registry.list_all():
        if tool.annotations["readOnlyHint"]:
            continue
        checked += 1
        method = tool.request["method"].upper()
        concrete = _concrete_tool_path(tool)
        match = resolve(concrete)
        if method in {"GET", "HEAD", "OPTIONS"}:
            # Non-read-only GET tools are checked explicitly in executor.execute_sync
            # (or in the inner view for get_prompt_template's first-draft path).
            continue
        inner_request = factory.generic(method, concrete)
        inner_request.resolver_match = match
        if not (
            _is_workspace_write(inner_request)
            or _is_annotation_queue_role_scoped_write_path(concrete)
        ):
            unguarded.append(f"{tool.name} ({method} {tool.request['path']})")

    assert checked > 0
    assert unguarded == []
