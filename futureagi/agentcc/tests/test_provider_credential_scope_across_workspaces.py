"""Regression tests for workspace scoping on provider credential endpoints."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

BASE_URL = "/agentcc/provider-credentials/"
_PUSH_TARGET = (
    "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
    "._push_config_to_gateway"
)


def _make_org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"cred-scope-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Scope User",
        organization=organization,
        organization_role=role,
        is_active=True,
    )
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
    **view_kwargs,
):
    clear_workspace_context()
    factory = APIRequestFactory()
    factory_fn = getattr(factory, method)
    request = (
        factory_fn(path, data=data, format="json")
        if data is not None
        else factory_fn(path)
    )
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    return AgentccProviderCredentialViewSet.as_view({method: action})(
        request, **view_kwargs
    )


def _create_cred(organization, workspace, provider_name, display_name):
    cred = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=provider_name,
        display_name=display_name,
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": f"sk-{provider_name}-fixture"}
        ),
        base_url="https://api.openai.com/v1",
        api_format="openai",
    )
    if workspace is None:
        # BaseModel.save fills the workspace from the request context, so an
        # organization-level (legacy) row is forced back to NULL.
        AgentccProviderCredential.no_workspace_objects.filter(pk=cred.pk).update(
            workspace=None
        )
        cred.refresh_from_db()
    return cred


@pytest.fixture
def workspace_pair(organization, user):
    ws_a = Workspace.objects.create(
        name="Credential Workspace A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="Credential Workspace B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return ws_a, ws_b


@pytest.mark.integration
@pytest.mark.api
class TestProviderCredentialWorkspaceScope:
    # Writes to provider credentials need an organization Owner or Admin
    # (test_provider_credential_workspace_scope.TestWritesNeedAnAdmin); the
    # write cases here act as an Admin who works in one workspace.
    def test_non_default_workspace_lists_its_own_and_org_level_credentials(
        self, organization, workspace, workspace_pair
    ):
        ws_a, ws_b = workspace_pair
        _create_cred(organization, ws_a, "openai", "Workspace A OpenAI")
        _create_cred(organization, ws_b, "anthropic", "Workspace B Anthropic")
        _create_cred(organization, None, "google", "Org Legacy Google")

        member_a = _make_org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (ws_a,)
        )

        response = _call(
            "get",
            "list",
            BASE_URL,
            member_a,
            organization=organization,
            workspace=ws_a,
        )

        assert response.status_code == status.HTTP_200_OK
        names = {row["provider_name"] for row in response.data["result"]}
        # Workspace B's row is hidden; the organization-level row is shared,
        # as on the Gateway Providers page.
        assert names == {"openai", "google"}

    def test_non_default_workspace_fetch_models_uses_org_level_credential(
        self, organization, workspace_pair
    ):
        ws_a, _ = workspace_pair
        legacy = _create_cred(organization, None, "openai", "Org Legacy OpenAI")
        assert legacy.workspace_id is None
        member_a = _make_org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (ws_a,)
        )

        with patch.object(
            AgentccProviderCredentialViewSet,
            "_fetch_models_from_provider",
            return_value=["gpt-4o"],
        ) as mock_fetch:
            response = _call(
                "post",
                "fetch_models",
                f"{BASE_URL}fetch_models/",
                member_a,
                organization=organization,
                workspace=ws_a,
                data={"provider_name": "openai"},
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["models"] == ["gpt-4o"]
        mock_fetch.assert_called_once()
        assert mock_fetch.call_args.args[2] == "sk-openai-fixture"

    def test_create_with_name_held_by_other_workspace_is_name_taken(
        self, organization, workspace_pair
    ):
        ws_a, ws_b = workspace_pair
        cred_a = _create_cred(organization, ws_a, "openai", "Workspace A OpenAI")
        member_b = _make_org_user(
            organization, Level.ADMIN, OrganizationRoles.ADMIN, (ws_b,)
        )

        with patch(_PUSH_TARGET, return_value=True) as mock_push:
            response = _call(
                "post",
                "create",
                BASE_URL,
                member_b,
                organization=organization,
                workspace=ws_b,
                data={
                    "provider_name": "openai",
                    "display_name": "Workspace B OpenAI",
                    "credentials": {"api_key": "sk-other-fixture"},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already in use" in str(response.data)
        assert "PATCH" not in str(response.data)
        mock_push.assert_not_called()
        cred_a.refresh_from_db()
        assert cred_a.workspace_id == ws_a.id
        assert cred_a.display_name == "Workspace A OpenAI"
        assert (
            AgentccProviderCredential.no_workspace_objects.filter(
                organization=organization, provider_name="openai", deleted=False
            ).count()
            == 1
        )

    def test_other_workspace_cannot_retrieve_update_rotate_or_delete(
        self, organization, workspace_pair
    ):
        ws_a, ws_b = workspace_pair
        cred_a = _create_cred(organization, ws_a, "openai", "Workspace A OpenAI")
        member_b = _make_org_user(
            organization, Level.ADMIN, OrganizationRoles.ADMIN, (ws_b,)
        )

        detail_url = f"{BASE_URL}{cred_a.id}/"

        get_resp = _call(
            "get",
            "retrieve",
            detail_url,
            member_b,
            organization=organization,
            workspace=ws_b,
            pk=str(cred_a.id),
        )
        assert get_resp.status_code == status.HTTP_404_NOT_FOUND

        patch_resp = _call(
            "patch",
            "partial_update",
            detail_url,
            member_b,
            organization=organization,
            workspace=ws_b,
            data={"display_name": "Modified"},
            pk=str(cred_a.id),
        )
        assert patch_resp.status_code == status.HTTP_404_NOT_FOUND

        rotate_resp = _call(
            "post",
            "rotate",
            f"{detail_url}rotate/",
            member_b,
            organization=organization,
            workspace=ws_b,
            data={"credentials": {"api_key": "sk-new-key-value"}},
            pk=str(cred_a.id),
        )
        assert rotate_resp.status_code == status.HTTP_404_NOT_FOUND

        delete_resp = _call(
            "delete",
            "destroy",
            detail_url,
            member_b,
            organization=organization,
            workspace=ws_b,
            pk=str(cred_a.id),
        )
        assert delete_resp.status_code == status.HTTP_404_NOT_FOUND

        cred_a.refresh_from_db()
        assert cred_a.deleted is False
        assert cred_a.display_name == "Workspace A OpenAI"

    def test_other_workspace_fetch_models_cannot_use_stored_credential(
        self, organization, workspace_pair
    ):
        ws_a, ws_b = workspace_pair
        _create_cred(organization, ws_a, "openai", "Workspace A OpenAI")
        member_b = _make_org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (ws_b,)
        )

        with patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session"
        ) as mock_session:
            response = _call(
                "post",
                "fetch_models",
                f"{BASE_URL}fetch_models/",
                member_b,
                organization=organization,
                workspace=ws_b,
                data={"provider_name": "openai"},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_session.assert_not_called()

    def test_create_binds_request_workspace_and_hides_from_other_workspace(
        self, organization, workspace_pair
    ):
        ws_a, ws_b = workspace_pair
        member_a = _make_org_user(
            organization, Level.ADMIN, OrganizationRoles.ADMIN, (ws_a,)
        )
        member_b = _make_org_user(
            organization, Level.ADMIN, OrganizationRoles.ADMIN, (ws_b,)
        )

        with patch(_PUSH_TARGET, return_value=True):
            create_resp = _call(
                "post",
                "create",
                BASE_URL,
                member_a,
                organization=organization,
                workspace=ws_a,
                data={
                    "provider_name": "openai",
                    "display_name": "Scoped OpenAI",
                    "credentials": {"api_key": "sk-scoped-fixture"},
                },
            )

        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization, provider_name="openai", deleted=False
        )
        assert cred.workspace_id == ws_a.id

        list_a = _call(
            "get", "list", BASE_URL, member_a, organization=organization, workspace=ws_a
        )
        list_b = _call(
            "get", "list", BASE_URL, member_b, organization=organization, workspace=ws_b
        )
        assert [r["provider_name"] for r in list_a.data["result"]] == ["openai"]
        assert list_b.data["result"] == []

    def test_member_without_workspace_reads_no_credentials(
        self, organization, workspace_pair
    ):
        ws_a, _ = workspace_pair
        cred_a = _create_cred(organization, ws_a, "openai", "Workspace A OpenAI")
        member_no_ws = _make_org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER
        )

        list_resp = _call(
            "get",
            "list",
            BASE_URL,
            member_no_ws,
            organization=organization,
            workspace=None,
        )
        assert list_resp.status_code == status.HTTP_200_OK
        assert list_resp.data["result"] == []

        detail_resp = _call(
            "get",
            "retrieve",
            f"{BASE_URL}{cred_a.id}/",
            member_no_ws,
            organization=organization,
            workspace=None,
            pk=str(cred_a.id),
        )
        assert detail_resp.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_without_workspace_reads_all_org_credentials(
        self, organization, workspace_pair
    ):
        ws_a, ws_b = workspace_pair
        _create_cred(organization, ws_a, "openai", "Workspace A OpenAI")
        _create_cred(organization, ws_b, "anthropic", "Workspace B Anthropic")
        admin_no_ws = _make_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

        list_resp = _call(
            "get",
            "list",
            BASE_URL,
            admin_no_ws,
            organization=organization,
            workspace=None,
        )
        assert list_resp.status_code == status.HTTP_200_OK
        assert {r["provider_name"] for r in list_resp.data["result"]} == {
            "openai",
            "anthropic",
        }

    def test_default_workspace_sees_default_and_null_rows_only(
        self, organization, workspace, workspace_pair
    ):
        ws_a, _ = workspace_pair
        assert workspace.is_default is True
        _create_cred(organization, workspace, "openai", "Default OpenAI")
        _create_cred(organization, None, "google", "Legacy Google")
        _create_cred(organization, ws_a, "anthropic", "Workspace A Anthropic")
        default_member = _make_org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace,)
        )

        list_resp = _call(
            "get",
            "list",
            BASE_URL,
            default_member,
            organization=organization,
            workspace=workspace,
        )
        assert list_resp.status_code == status.HTTP_200_OK
        assert {r["provider_name"] for r in list_resp.data["result"]} == {
            "openai",
            "google",
        }
