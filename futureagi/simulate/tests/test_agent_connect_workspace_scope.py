"""Workspace and organization scoping for agent connect read and write views.

``_ConnectView._scope`` must rely strictly on the organization and workspace
resolved for the request — never falling back to ``request.user.organization``
or ``request.user.workspace`` — and ``ConnectedAgentView`` must read nothing
for a non-admin caller with no workspace instead of reading through the
organization's default workspace.
"""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import Workspace
from accounts.models.workspace import WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.models import AgentDefinition, AgentScan
from simulate.services.harness_agent_changes import HeadResult
from simulate.services.harness_agent_versions import agent_version_secret_ref
from simulate.services.harness_github import GitHubResponse
from simulate.tests.test_agent_definition_api import _connect_vapi
from simulate.tests.test_provider_sync import GET, VAPI, provider_answer
from simulate.views.agent_connect import (
    AgentConnectView,
    AgentFoundCheckView,
    AgentScanView,
    ConnectedAgentView,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

SCAN_URL = "/simulate/agents/scan/"
CONNECT_URL = "/simulate/agents/connect/"
CONNECTED_URL = "/simulate/agents/connected/"
VAPI_QUERY = {"connector": "vapi", "assistant_id": "asst-1"}
EMPTY_CONNECTED = {"agent_id": None, "agent_name": None, "secret_refs": {}}
PUBLIC_SOURCE = {
    "kind": "github",
    "repository": "acme/support-agent",
    "ref": "main",
}
CONNECT_SOURCE = {
    **PUBLIC_SOURCE,
    "commit_sha": "a" * 40,
}
GITHUB_LOOKUP = "simulate.services.harness_agent_changes.github_repository"
GITHUB_HEAD = "simulate.services.harness_agent_changes.github_head"
GITHUB_GET = "simulate.services.harness_github.github_get"
GITHUB_REQUESTS_GET = "simulate.services.harness_github.requests.get"
UPLOADED_FINGERPRINT = "simulate.services.agent_connect.uploaded_fingerprint"
SCHEDULE_SCAN = "simulate.tasks.agent_scans.schedule_agent_scan"


@pytest.fixture(autouse=True)
def _clean_workspace_and_flags(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False
    clear_workspace_context()
    unexpected_github_calls: list[str] = []

    def _forbid_github_call(target, *args, **kwargs):
        msg = (
            f"Unexpected live GitHub network call ({target!r}); "
            "stub the GitHub helper instead of calling api.github.com."
        )
        unexpected_github_calls.append(msg)
        raise AssertionError(msg)

    with (
        patch(GITHUB_GET, side_effect=_forbid_github_call),
        patch(GITHUB_REQUESTS_GET, side_effect=_forbid_github_call),
    ):
        yield
    clear_workspace_context()
    assert not unexpected_github_calls, "\n".join(unexpected_github_calls)


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Secondary Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def github_source_stub():
    public = GitHubResponse("ok", {"id": 7, "private": False})
    head = HeadResult("ok", "a" * 40)
    with (
        patch(GITHUB_LOOKUP, return_value=public),
        patch(GITHUB_HEAD, return_value=head),
        patch(UPLOADED_FINGERPRINT, return_value=None),
        patch(SCHEDULE_SCAN),
    ):
        yield


def _member(organization, workspace, *, prefix="connect-member"):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix=prefix,
    )


def _withdraw_workspace(member, workspace):
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)


def _jwt_client(user, organization, workspace=None):
    """Log in through ``/accounts/token/`` so real JWT authentication runs."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    clear_workspace_context()
    creds = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        creds["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**creds)
    return client


def _create_connected_vapi_agent(organization, workspace, owner, assistant_id="asst-1"):
    client = _jwt_client(owner, organization, workspace)
    with patch(GET, return_value=provider_answer(200, VAPI)):
        response = _connect_vapi(client, "Harbor", assistant_id=assistant_id)
    assert response.status_code == status.HTTP_201_CREATED, response.content
    clear_workspace_context()
    return response.json()["agent"]["id"]


def _direct_get(
    view,
    path,
    *,
    user,
    organization,
    workspace,
    query=None,
    headers=None,
    no_workspace_access=False,
):
    if workspace is None:
        clear_workspace_context()
    request = APIRequestFactory().get(path, query or {}, **(headers or {}))
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        request.no_workspace_access = True
    force_authenticate(request, user=user)
    return view.as_view()(request)


def _direct_post(
    view,
    path,
    payload,
    *,
    user,
    organization,
    workspace,
    headers=None,
    no_workspace_access=False,
    **kwargs,
):
    if workspace is None:
        clear_workspace_context()
    request = APIRequestFactory().post(path, payload, format="json", **(headers or {}))
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        request.no_workspace_access = True
    force_authenticate(request, user=user)
    return view.as_view()(request, **kwargs)


class TestConnectedAgentViewWorkspaceScope:
    def test_non_admin_with_no_workspace_reads_nothing_on_connected_agent_view(
        self, organization, workspace, other_workspace, user, monkeypatch
    ):
        connected_id = _create_connected_vapi_agent(organization, workspace, user)
        member = _member(organization, other_workspace, prefix="no-ws-member")
        _withdraw_workspace(member, other_workspace)

        # Real JWT HTTP request without a workspace is denied before returning
        # any default-workspace connected agent details.
        jwt_client = _jwt_client(member, organization, workspace=None)
        http_response = jwt_client.get(CONNECTED_URL, VAPI_QUERY)
        assert http_response.status_code == status.HTTP_403_FORBIDDEN
        assert http_response.json().get("code") == NO_WORKSPACE_ACCESS_CODE
        assert connected_id not in http_response.content.decode()
        assert "VAPI_API_KEY" not in http_response.content.decode()

        # Even if a non-admin caller reaches ConnectedAgentView directly with
        # request.workspace=None (and user.workspace pointing at the default
        # workspace), the view itself must read nothing rather than reading
        # through the default workspace.
        monkeypatch.setattr(member, "workspace", workspace, raising=False)
        direct = _direct_get(
            ConnectedAgentView,
            CONNECTED_URL,
            user=member,
            organization=organization,
            workspace=None,
            query=VAPI_QUERY,
        )
        assert direct.status_code == status.HTTP_200_OK, direct.data
        assert direct.data == EMPTY_CONNECTED

        # A request marked no_workspace_access also reads nothing even for an owner.
        marked = _direct_get(
            ConnectedAgentView,
            CONNECTED_URL,
            user=user,
            organization=organization,
            workspace=None,
            query=VAPI_QUERY,
            no_workspace_access=True,
        )
        assert marked.status_code == status.HTTP_200_OK, marked.data
        assert marked.data == EMPTY_CONNECTED

    def test_connected_agent_view_isolation_and_controls_over_jwt_http(
        self, organization, workspace, other_workspace, user
    ):
        connected_id = _create_connected_vapi_agent(organization, workspace, user)
        default_member = _member(organization, workspace, prefix="default-ws-member")
        other_member = _member(organization, other_workspace, prefix="other-ws-member")

        # Member seated in the default workspace reads the connected agent.
        default_client = _jwt_client(default_member, organization, workspace)
        found = default_client.get(CONNECTED_URL, VAPI_QUERY)
        assert found.status_code == status.HTTP_200_OK, found.content
        assert found.json() == {
            "agent_id": connected_id,
            "agent_name": "Harbor",
            "secret_refs": {
                "VAPI_API_KEY": agent_version_secret_ref("VAPI_API_KEY"),
            },
        }

        # Member seated only in another workspace reads nothing in their workspace
        # and is denied when sending the default workspace header.
        other_client = _jwt_client(other_member, organization, other_workspace)
        isolated = other_client.get(CONNECTED_URL, VAPI_QUERY)
        assert isolated.status_code == status.HTTP_200_OK, isolated.content
        assert isolated.json() == EMPTY_CONNECTED

        forbidden_client = _jwt_client(other_member, organization, workspace)
        forbidden = forbidden_client.get(CONNECTED_URL, VAPI_QUERY)
        assert forbidden.status_code == status.HTTP_403_FORBIDDEN

        # Org Owner without a workspace still resolves the default workspace agent.
        owner_direct = _direct_get(
            ConnectedAgentView,
            CONNECTED_URL,
            user=user,
            organization=organization,
            workspace=None,
            query=VAPI_QUERY,
        )
        assert owner_direct.status_code == status.HTTP_200_OK, owner_direct.data
        assert str(owner_direct.data["agent_id"]) == connected_id

        # Missing request.organization (with user.organization set) fails closed
        # with 404, and an unauthorized X-Workspace-Id header returns 403.
        no_org = _direct_get(
            ConnectedAgentView,
            CONNECTED_URL,
            user=user,
            organization=None,
            workspace=None,
            query=VAPI_QUERY,
        )
        assert no_org.status_code == status.HTTP_404_NOT_FOUND, no_org.data
        assert no_org.data["code"] == "organization_not_found"

        bad_header = _direct_get(
            ConnectedAgentView,
            CONNECTED_URL,
            user=other_member,
            organization=organization,
            workspace=None,
            query=VAPI_QUERY,
            headers={"HTTP_X_WORKSPACE_ID": str(workspace.id)},
        )
        assert bad_header.status_code == status.HTTP_403_FORBIDDEN


class TestConnectViewWritePathScope:
    @pytest.mark.usefixtures("github_source_stub")
    def test_write_paths_reject_missing_request_organization_without_user_fallback(
        self, organization, workspace, user, monkeypatch
    ):
        agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Pending Check",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        assert user.organization == organization
        monkeypatch.setattr(user, "workspace", workspace, raising=False)

        scan_resp = _direct_post(
            AgentScanView,
            SCAN_URL,
            PUBLIC_SOURCE,
            user=user,
            organization=None,
            workspace=None,
        )
        assert scan_resp.status_code == status.HTTP_404_NOT_FOUND, scan_resp.data
        assert scan_resp.data["code"] == "organization_not_found"
        assert not AgentScan.no_workspace_objects.filter(
            organization=organization
        ).exists()

        connect_resp = _direct_post(
            AgentConnectView,
            CONNECT_URL,
            {**CONNECT_SOURCE, "name": "Fallback Agent"},
            user=user,
            organization=None,
            workspace=None,
        )
        assert connect_resp.status_code == status.HTTP_404_NOT_FOUND, connect_resp.data
        assert connect_resp.data["code"] == "organization_not_found"
        assert not AgentDefinition.no_workspace_objects.filter(
            organization=organization, agent_name="Fallback Agent"
        ).exists()

        found_resp = _direct_post(
            AgentFoundCheckView,
            f"/simulate/agent-definitions/{agent.id}/found-check/",
            {},
            user=user,
            organization=None,
            workspace=None,
            agent_id=agent.id,
        )
        assert found_resp.status_code == status.HTTP_404_NOT_FOUND, found_resp.data
        assert found_resp.data["code"] == "organization_not_found"
        agent.refresh_from_db()
        assert agent.found_checked_at is None

    @pytest.mark.usefixtures("github_source_stub")
    def test_write_paths_do_not_fall_back_to_user_workspace(
        self, organization, other_workspace, user, monkeypatch
    ):
        # Attach a stale workspace to user while leaving request.workspace=None.
        # Restoring the old user.workspace fallback would bind both created
        # rows to other_workspace instead of leaving workspace unset.
        monkeypatch.setattr(user, "workspace", other_workspace, raising=False)

        scan_resp = _direct_post(
            AgentScanView,
            SCAN_URL,
            PUBLIC_SOURCE,
            user=user,
            organization=organization,
            workspace=None,
        )
        assert scan_resp.status_code == status.HTTP_202_ACCEPTED, scan_resp.data
        scan = AgentScan.no_workspace_objects.get(id=scan_resp.data["id"])
        assert scan.organization_id == organization.id
        assert scan.workspace_id is None

        connect_resp = _direct_post(
            AgentConnectView,
            CONNECT_URL,
            {**CONNECT_SOURCE, "name": "Org Scoped Agent"},
            user=user,
            organization=organization,
            workspace=None,
        )
        assert connect_resp.status_code == status.HTTP_201_CREATED, connect_resp.data
        definition = AgentDefinition.no_workspace_objects.get(
            id=connect_resp.data["agent_id"]
        )
        assert definition.organization_id == organization.id
        assert definition.workspace_id is None

    @pytest.mark.usefixtures("github_source_stub")
    def test_non_admin_without_workspace_denied_on_write_paths_http_and_view(
        self, organization, workspace, other_workspace, monkeypatch
    ):
        agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Default WS Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        member = _member(organization, other_workspace, prefix="write-no-ws")
        _withdraw_workspace(member, other_workspace)

        jwt_client = _jwt_client(member, organization, workspace=None)
        for path, payload in (
            (SCAN_URL, PUBLIC_SOURCE),
            (CONNECT_URL, {**CONNECT_SOURCE, "name": "Blocked Connect"}),
            (f"/simulate/agent-definitions/{agent.id}/found-check/", {}),
        ):
            response = jwt_client.post(path, payload, format="json")
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
            assert response.json().get("code") == NO_WORKSPACE_ACCESS_CODE

        monkeypatch.setattr(member, "workspace", workspace, raising=False)
        scan_direct = _direct_post(
            AgentScanView,
            SCAN_URL,
            PUBLIC_SOURCE,
            user=member,
            organization=organization,
            workspace=None,
        )
        assert scan_direct.status_code == status.HTTP_403_FORBIDDEN

        connect_direct = _direct_post(
            AgentConnectView,
            CONNECT_URL,
            {**CONNECT_SOURCE, "name": "Blocked Connect"},
            user=member,
            organization=organization,
            workspace=None,
        )
        assert connect_direct.status_code == status.HTTP_403_FORBIDDEN

        found_direct = _direct_post(
            AgentFoundCheckView,
            f"/simulate/agent-definitions/{agent.id}/found-check/",
            {},
            user=member,
            organization=organization,
            workspace=None,
            agent_id=agent.id,
        )
        assert found_direct.status_code == status.HTTP_403_FORBIDDEN

        assert not AgentScan.no_workspace_objects.filter(
            organization=organization
        ).exists()
        assert not AgentDefinition.no_workspace_objects.filter(
            organization=organization, agent_name="Blocked Connect"
        ).exists()
        agent.refresh_from_db()
        assert agent.found_checked_at is None

    @pytest.mark.usefixtures("github_source_stub")
    def test_valid_workspace_member_write_paths_and_cross_workspace_found_check(
        self, organization, workspace, other_workspace
    ):
        default_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Default WS Only",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        other_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Secondary WS Only",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=other_workspace,
        )
        member = _member(organization, other_workspace, prefix="valid-ws-member")
        client = _jwt_client(member, organization, other_workspace)

        scan_resp = client.post(SCAN_URL, PUBLIC_SOURCE, format="json")
        assert scan_resp.status_code == status.HTTP_202_ACCEPTED, scan_resp.content
        scan = AgentScan.no_workspace_objects.get(id=scan_resp.json()["id"])
        assert scan.workspace_id == other_workspace.id

        connect_resp = client.post(
            CONNECT_URL,
            {**CONNECT_SOURCE, "name": "Member Connected Agent"},
            format="json",
        )
        assert connect_resp.status_code == status.HTTP_201_CREATED, connect_resp.content
        created = AgentDefinition.no_workspace_objects.get(
            id=connect_resp.json()["agent_id"]
        )
        assert created.workspace_id == other_workspace.id

        # Member can confirm an agent in their workspace, not one in another workspace.
        cross_ws = client.post(
            f"/simulate/agent-definitions/{default_agent.id}/found-check/",
            {},
            format="json",
        )
        assert cross_ws.status_code == status.HTTP_404_NOT_FOUND
        default_agent.refresh_from_db()
        assert default_agent.found_checked_at is None

        own_ws = client.post(
            f"/simulate/agent-definitions/{other_agent.id}/found-check/",
            {},
            format="json",
        )
        assert own_ws.status_code == status.HTTP_200_OK, own_ws.content
        other_agent.refresh_from_db()
        assert other_agent.found_checked_at is not None
