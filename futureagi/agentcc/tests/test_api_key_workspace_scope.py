"""Workspace scoping for AgentccAPIKeyViewSet list and detail routes."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.views.api_key import AgentccAPIKeyViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

pytestmark = pytest.mark.django_db

API_KEYS_URL = "/agentcc/api-keys/"


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"apikey-scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="apikey-scope",
        organization=organization,
        organization_role=role,
    )
    if organization is not None:
        membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
            user=user,
            organization=organization,
            defaults={"role": role, "level": level, "is_active": True},
        )
        for ws in workspaces:
            WorkspaceMembership.no_workspace_objects.update_or_create(
                user=user,
                workspace=ws,
                defaults={
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                    "level": Level.WORKSPACE_MEMBER,
                    "organization_membership": membership,
                    "is_active": True,
                },
            )
    return user


def _call(
    method,
    action,
    path,
    user,
    *,
    organization,
    workspace,
    data=None,
    no_workspace_access=False,
    **view_kwargs,
):
    """Invoke AgentccAPIKeyViewSet as authentication leaves the request."""
    clear_workspace_context()
    factory = APIRequestFactory()
    if method == "get":
        request = factory.get(path)
    elif method == "delete":
        request = factory.delete(path)
    else:
        request = getattr(factory, method)(path, data or {}, format="json")
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        setattr(request, NO_WORKSPACE_ACCESS, True)
    force_authenticate(request, user=user)
    return AgentccAPIKeyViewSet.as_view({method: action})(request, **view_kwargs)


def _gateway_ids(response):
    return {row["gateway_key_id"] for row in response.data["result"]}


@pytest.fixture
def two_workspaces(organization, user):
    workspace_a = Workspace.no_workspace_objects.create(
        name="API Key Scope A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.no_workspace_objects.create(
        name="API Key Scope B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return workspace_a, workspace_b


@pytest.fixture
def scoped_keys(organization, workspace, two_workspaces):
    workspace_a, workspace_b = two_workspaces
    project_a = AgentccProject.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_a,
        name="Scope Project A",
    )
    project_b = AgentccProject.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_b,
        name="Scope Project B",
    )
    other_org = Organization.objects.create(name="API Key Scope Other Org")

    return {
        "org_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-org",
            name="org-key",
            organization=organization,
            workspace=None,
        ),
        "default_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-default",
            name="default-key",
            organization=organization,
            workspace=workspace,
        ),
        "key_a": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-ws-a",
            name="ws-a-key",
            organization=organization,
            workspace=workspace_a,
        ),
        "key_b": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-ws-b",
            name="ws-b-key",
            organization=organization,
            workspace=workspace_b,
        ),
        "project_a_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-proj-a",
            name="proj-a-key",
            organization=organization,
            workspace=None,
            project=project_a,
        ),
        "project_b_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-proj-b",
            name="proj-b-key",
            organization=organization,
            workspace=None,
            project=project_b,
        ),
        "other_org_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-other-org",
            name="other-org-key",
            organization=other_org,
            workspace=None,
        ),
        "deleted_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-deleted",
            name="deleted-key",
            organization=organization,
            workspace=workspace_a,
            deleted=True,
        ),
    }


class TestAgentccAPIKeyWorkspaceScope:
    def test_workspace_member_lists_only_own_workspace_and_org_level_keys(
        self, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )

        response = _call(
            "get",
            "list",
            API_KEYS_URL,
            member,
            organization=organization,
            workspace=workspace_a,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _gateway_ids(response) == {"gw-org", "gw-ws-a", "gw-proj-a"}

    def test_default_workspace_member_lists_default_and_org_keys_not_other_workspaces(
        self, organization, workspace, scoped_keys
    ):
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace]
        )

        response = _call(
            "get",
            "list",
            API_KEYS_URL,
            member,
            organization=organization,
            workspace=workspace,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _gateway_ids(response) == {"gw-org", "gw-default"}

    @pytest.mark.parametrize(
        "hidden_key",
        ["key_b", "project_b_key", "default_key", "other_org_key", "deleted_key"],
    )
    def test_workspace_member_cannot_retrieve_out_of_scope_key(
        self, organization, two_workspaces, scoped_keys, hidden_key
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys[hidden_key]

        response = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("visible_key", ["key_a", "project_a_key", "org_key"])
    def test_workspace_member_can_retrieve_in_scope_key(
        self, organization, two_workspaces, scoped_keys, visible_key
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys[visible_key]

        response = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["id"] == str(key.id)

    @pytest.mark.parametrize("hidden_key", ["key_b", "project_b_key"])
    @patch("agentcc.views.api_key.auth_bridge")
    def test_workspace_member_cannot_mutate_other_workspace_key(
        self, mock_bridge, organization, two_workspaces, scoped_keys, hidden_key
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys[hidden_key]
        detail_url = f"{API_KEYS_URL}{key.id}/"

        for method, action, path, payload in (
            ("patch", "partial_update", detail_url, {"name": "renamed"}),
            ("put", "update", detail_url, {"name": "renamed"}),
            ("post", "revoke", f"{detail_url}revoke/", None),
            ("delete", "destroy", detail_url, None),
        ):
            response = _call(
                method,
                action,
                path,
                member,
                organization=organization,
                workspace=workspace_a,
                data=payload,
                pk=str(key.id),
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

        mock_bridge.update_key.assert_not_called()
        mock_bridge.revoke_key.assert_not_called()
        stored = AgentccAPIKey._base_manager.get(id=key.id)
        assert stored.deleted is False
        assert stored.status == AgentccAPIKey.ACTIVE

    @patch("agentcc.views.api_key.auth_bridge")
    def test_workspace_member_can_update_and_revoke_own_workspace_key(
        self, mock_bridge, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys["key_a"]
        mock_bridge.update_key.return_value = key
        mock_bridge.revoke_key.return_value = (key, False)

        patch_resp = _call(
            "patch",
            "partial_update",
            f"{API_KEYS_URL}{key.id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            data={"name": "updated_name"},
            pk=str(key.id),
        )
        revoke_resp = _call(
            "post",
            "revoke",
            f"{API_KEYS_URL}{key.id}/revoke/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )

        assert patch_resp.status_code == status.HTTP_200_OK
        assert revoke_resp.status_code == status.HTTP_200_OK
        mock_bridge.update_key.assert_called_once()
        mock_bridge.revoke_key.assert_called_once_with(key)


class TestAgentccAPIKeyNoWorkspaceRule:
    @pytest.mark.parametrize(
        "level, role",
        [
            (Level.MEMBER, OrganizationRoles.MEMBER),
            (Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY),
        ],
    )
    def test_below_admin_without_workspace_lists_no_keys(
        self, organization, scoped_keys, level, role
    ):
        member = _org_user(organization, level, role)

        response = _call(
            "get",
            "list",
            API_KEYS_URL,
            member,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == []

    @pytest.mark.parametrize("key_name", ["org_key", "key_a", "key_b"])
    @patch("agentcc.views.api_key.auth_bridge")
    def test_member_without_workspace_gets_404_on_detail_and_mutations(
        self, mock_bridge, organization, scoped_keys, key_name
    ):
        member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
        key = scoped_keys[key_name]
        detail_url = f"{API_KEYS_URL}{key.id}/"

        for method, action, path, payload in (
            ("get", "retrieve", detail_url, None),
            ("patch", "partial_update", detail_url, {"name": "renamed"}),
            ("post", "revoke", f"{detail_url}revoke/", None),
            ("delete", "destroy", detail_url, None),
        ):
            response = _call(
                method,
                action,
                path,
                member,
                organization=organization,
                workspace=None,
                data=payload,
                pk=str(key.id),
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

        mock_bridge.update_key.assert_not_called()
        mock_bridge.revoke_key.assert_not_called()

    @pytest.mark.parametrize(
        "level, role",
        [
            (Level.ADMIN, OrganizationRoles.ADMIN),
            (Level.OWNER, OrganizationRoles.OWNER),
        ],
    )
    def test_admin_and_owner_without_workspace_read_every_org_key(
        self, organization, scoped_keys, level, role
    ):
        admin = _org_user(organization, level, role)

        list_resp = _call(
            "get",
            "list",
            API_KEYS_URL,
            admin,
            organization=organization,
            workspace=None,
        )
        assert list_resp.status_code == status.HTTP_200_OK
        assert _gateway_ids(list_resp) == {
            "gw-org",
            "gw-default",
            "gw-ws-a",
            "gw-ws-b",
            "gw-proj-a",
            "gw-proj-b",
        }

        detail_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['key_b'].id}/",
            admin,
            organization=organization,
            workspace=None,
            pk=str(scoped_keys["key_b"].id),
        )
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.data["result"]["id"] == str(scoped_keys["key_b"].id)

        other_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['other_org_key'].id}/",
            admin,
            organization=organization,
            workspace=None,
            pk=str(scoped_keys["other_org_key"].id),
        )
        assert other_resp.status_code == status.HTTP_404_NOT_FOUND

    def test_marked_no_workspace_access_request_reads_no_keys(
        self, organization, scoped_keys
    ):
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

        list_resp = _call(
            "get",
            "list",
            API_KEYS_URL,
            admin,
            organization=organization,
            workspace=None,
            no_workspace_access=True,
        )
        detail_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['org_key'].id}/",
            admin,
            organization=organization,
            workspace=None,
            no_workspace_access=True,
            pk=str(scoped_keys["org_key"].id),
        )

        assert list_resp.status_code == status.HTTP_200_OK
        assert list_resp.data["result"] == []
        assert detail_resp.status_code == status.HTTP_404_NOT_FOUND

    def test_request_without_organization_reads_no_keys(self, scoped_keys):
        unscoped_user = _org_user(None, Level.MEMBER, OrganizationRoles.MEMBER)

        list_resp = _call(
            "get",
            "list",
            API_KEYS_URL,
            unscoped_user,
            organization=None,
            workspace=None,
        )
        detail_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['org_key'].id}/",
            unscoped_user,
            organization=None,
            workspace=None,
            pk=str(scoped_keys["org_key"].id),
        )

        assert list_resp.status_code == status.HTTP_200_OK
        assert list_resp.data["result"] == []
        assert detail_resp.status_code == status.HTTP_404_NOT_FOUND


def _jwt_client(user, organization, workspace=None):
    """Sign in via /accounts/token/ so real APIKeyAuthentication and middleware run."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.json()
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _json_gateway_ids(response):
    return {row["gateway_key_id"] for row in response.json()["result"]}


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyWorkspaceScopeHTTP:
    """Real-user HTTP tests through /accounts/token/, APIKeyAuthentication, and URLs."""

    @pytest.fixture(autouse=True)
    def _reset_context(self):
        clear_workspace_context()
        yield
        clear_workspace_context()

    def test_workspace_member_list_and_detail_scoped_through_real_http(
        self, organization, two_workspaces, scoped_keys
    ):
        workspace_a, workspace_b = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        client = _jwt_client(member, organization, workspace_a)

        list_resp = client.get(API_KEYS_URL)
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.json()
        assert _json_gateway_ids(list_resp) == {"gw-org", "gw-ws-a", "gw-proj-a"}

        for visible_name in ("key_a", "project_a_key", "org_key"):
            key = scoped_keys[visible_name]
            detail_resp = client.get(f"{API_KEYS_URL}{key.id}/")
            assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.json()
            assert detail_resp.json()["result"]["id"] == str(key.id)

        for hidden_name in (
            "key_b",
            "project_b_key",
            "default_key",
            "other_org_key",
            "deleted_key",
        ):
            key = scoped_keys[hidden_name]
            detail_resp = client.get(f"{API_KEYS_URL}{key.id}/")
            assert detail_resp.status_code == status.HTTP_404_NOT_FOUND, hidden_name

        # Requesting workspace_b directly via header is denied by real auth.
        other_ws_client = _jwt_client(member, organization, workspace_b)
        denied_resp = other_ws_client.get(API_KEYS_URL)
        assert denied_resp.status_code == status.HTTP_403_FORBIDDEN, denied_resp.json()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_workspace_member_mutations_scoped_through_real_http(
        self, mock_bridge, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        client = _jwt_client(member, organization, workspace_a)

        for hidden_name in ("key_b", "project_b_key"):
            key = scoped_keys[hidden_name]
            detail_url = f"{API_KEYS_URL}{key.id}/"
            resp = client.patch(detail_url, {"name": "renamed"}, format="json")
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            resp = client.put(detail_url, {"name": "renamed"}, format="json")
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            resp = client.post(f"{detail_url}revoke/")
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            resp = client.delete(detail_url)
            assert resp.status_code == status.HTTP_404_NOT_FOUND

            stored = AgentccAPIKey._base_manager.get(id=key.id)
            assert stored.deleted is False
            assert stored.status == AgentccAPIKey.ACTIVE

        mock_bridge.update_key.assert_not_called()
        mock_bridge.revoke_key.assert_not_called()

        own_key = scoped_keys["key_a"]
        mock_bridge.update_key.return_value = own_key
        mock_bridge.revoke_key.return_value = (own_key, False)

        patch_resp = client.patch(
            f"{API_KEYS_URL}{own_key.id}/",
            {"name": "updated_name"},
            format="json",
        )
        revoke_resp = client.post(f"{API_KEYS_URL}{own_key.id}/revoke/")

        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
        assert revoke_resp.status_code == status.HTTP_200_OK, revoke_resp.json()
        assert patch_resp.json()["result"]["id"] == str(own_key.id)
        assert revoke_resp.json()["result"]["id"] == str(own_key.id)
        mock_bridge.update_key.assert_called_once()
        mock_bridge.revoke_key.assert_called_once_with(own_key)

    def test_default_workspace_member_and_admin_switch_scoped_through_real_http(
        self, organization, workspace, two_workspaces, scoped_keys
    ):
        workspace_a, workspace_b = two_workspaces
        default_member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace]
        )
        default_client = _jwt_client(default_member, organization, workspace)

        default_list = default_client.get(API_KEYS_URL)
        assert default_list.status_code == status.HTTP_200_OK, default_list.json()
        assert _json_gateway_ids(default_list) == {"gw-org", "gw-default"}
        resp = default_client.get(f"{API_KEYS_URL}{scoped_keys['key_a'].id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        resp = default_client.get(f"{API_KEYS_URL}{scoped_keys['default_key'].id}/")
        assert resp.status_code == status.HTTP_200_OK

        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
        admin_ws_a = _jwt_client(admin, organization, workspace_a)
        resp_a = admin_ws_a.get(API_KEYS_URL)
        assert resp_a.status_code == status.HTTP_200_OK, resp_a.json()
        assert _json_gateway_ids(resp_a) == {"gw-org", "gw-ws-a", "gw-proj-a"}
        resp = admin_ws_a.get(f"{API_KEYS_URL}{scoped_keys['key_b'].id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

        admin_ws_b = _jwt_client(admin, organization, workspace_b)
        resp_b = admin_ws_b.get(API_KEYS_URL)
        assert resp_b.status_code == status.HTTP_200_OK, resp_b.json()
        assert _json_gateway_ids(resp_b) == {"gw-org", "gw-ws-b", "gw-proj-b"}
        resp = admin_ws_b.get(f"{API_KEYS_URL}{scoped_keys['key_a'].id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_seatless_member_denied_through_real_http(self, organization, scoped_keys):
        seatless = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
        client = _jwt_client(seatless, organization, workspace=None)

        list_resp = client.get(API_KEYS_URL)
        detail_resp = client.get(f"{API_KEYS_URL}{scoped_keys['org_key'].id}/")

        assert list_resp.status_code == status.HTTP_403_FORBIDDEN, list_resp.json()
        assert list_resp.json()["code"] == NO_WORKSPACE_ACCESS_CODE
        assert detail_resp.status_code == status.HTTP_403_FORBIDDEN, detail_resp.json()
        assert detail_resp.json()["code"] == NO_WORKSPACE_ACCESS_CODE
