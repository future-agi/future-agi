"""Playground default model selection stays within the request's provider scope."""

import datetime
import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.views.gateway import AgentccGatewayViewSet
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

PLAYGROUND_URL = "/agentcc/gateways/default/test-playground/"
BODY = {"prompt": "hello"}
PROVIDER_KEY = "test-playground-provider-key"

ROLES = {
    "admin": (Level.ADMIN, OrganizationRoles.ADMIN),
    "member": (Level.MEMBER, OrganizationRoles.MEMBER),
}


@pytest.fixture
def gateway_chat_post():
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key"),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-key", "sk-test-playground"),
        ),
    ):
        post = http_client.return_value.__enter__.return_value.post
        post.return_value = MagicMock(status_code=200, content=b"", headers={})
        yield post


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Playground Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _utc(hour, minute=0):
    return datetime.datetime(2026, 6, 1, hour, minute, tzinfo=datetime.UTC)


def _provider(
    organization,
    name,
    models_list,
    *,
    workspace=None,
    created_at=None,
    provider_id=None,
    is_active=True,
    deleted=False,
):
    kwargs = {
        "organization": organization,
        "workspace": workspace,
        "provider_name": name,
        "display_name": name,
        "encrypted_credentials": CredentialManager.encrypt({"api_key": PROVIDER_KEY}),
        "models_list": models_list,
        "is_active": is_active,
        "deleted": deleted,
    }
    if provider_id is not None:
        kwargs["id"] = provider_id
    row = AgentccProviderCredential.no_workspace_objects.create(**kwargs)
    updates = {"workspace": workspace}
    if created_at is not None:
        updates["created_at"] = created_at
    rows = AgentccProviderCredential.no_workspace_objects.filter(pk=row.pk)
    rows.update(**updates)
    row.refresh_from_db()
    assert row.workspace_id == (workspace.id if workspace else None)
    return row


def _org_user(organization, role):
    level, org_role = ROLES[role]
    user = User.objects.create_user(
        email=f"playground-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="playground",
        organization=organization,
        organization_role=org_role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": level, "is_active": True},
    )
    return user


def _post_playground_without_workspace(user, organization):
    clear_workspace_context()
    request = APIRequestFactory().post(PLAYGROUND_URL, BODY, format="json")
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    view = AgentccGatewayViewSet.as_view({"post": "test_playground"})
    return view(request, pk="default")


@pytest.mark.integration
@pytest.mark.api
class TestPlaygroundDefaultModelScope:
    def test_other_workspace_provider_is_never_chosen(
        self, organization, auth_client, other_workspace, gateway_chat_post
    ):
        _provider(
            organization,
            "other-only",
            ["other-ws-model"],
            workspace=other_workspace,
            created_at=_utc(9),
        )

        response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        gateway_chat_post.assert_not_called()

    def test_other_workspace_providers_are_skipped_for_same_workspace_provider(
        self, organization, workspace, auth_client, other_workspace, gateway_chat_post
    ):
        _provider(
            organization,
            "other-early",
            ["other-early-model"],
            workspace=other_workspace,
            created_at=_utc(9),
        )
        _provider(
            organization,
            "same-inactive",
            ["inactive-model"],
            workspace=workspace,
            created_at=_utc(9, 30),
            is_active=False,
        )
        _provider(
            organization,
            "same-deleted",
            ["deleted-model"],
            workspace=workspace,
            created_at=_utc(9, 45),
            deleted=True,
        )
        _provider(
            organization,
            "same-active",
            ["same-ws-model"],
            workspace=workspace,
            created_at=_utc(10),
        )
        _provider(
            organization,
            "other-late",
            ["other-late-model"],
            workspace=other_workspace,
            created_at=_utc(11),
        )

        response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["model"] == "same-ws-model"
        gateway_chat_post.assert_called_once()
        assert gateway_chat_post.call_args.kwargs["json"]["model"] == "same-ws-model"

    def test_organization_level_provider_is_chosen_in_workspace_request(
        self, organization, auth_client, other_workspace, gateway_chat_post
    ):
        _provider(
            organization,
            "org-provider",
            ["org-default-model"],
            workspace=None,
            created_at=_utc(10),
        )
        _provider(
            organization,
            "other-ws-provider",
            ["other-ws-model"],
            workspace=other_workspace,
            created_at=_utc(11),
        )

        response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["model"] == "org-default-model"
        sent = gateway_chat_post.call_args.kwargs["json"]["model"]
        assert sent == "org-default-model"

    def test_in_scope_providers_follow_created_at_order(
        self, organization, workspace, auth_client, gateway_chat_post
    ):
        _provider(
            organization,
            "earlier-org",
            ["first-org-model"],
            workspace=None,
            created_at=_utc(10),
        )
        _provider(
            organization,
            "later-workspace",
            ["second-ws-model"],
            workspace=workspace,
            created_at=_utc(11),
        )

        response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["model"] == "first-org-model"

    def test_in_scope_providers_break_created_at_ties_by_id(
        self, organization, workspace, auth_client, gateway_chat_post
    ):
        low_id, high_id = sorted([uuid.uuid4(), uuid.uuid4()])
        tie_time = _utc(12)
        _provider(
            organization,
            "higher-id-created-first",
            ["high-id-model"],
            workspace=workspace,
            created_at=tie_time,
            provider_id=high_id,
        )
        _provider(
            organization,
            "lower-id-created-second",
            ["low-id-model"],
            workspace=workspace,
            created_at=tie_time,
            provider_id=low_id,
        )

        response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["model"] == "low-id-model"

    def test_skips_empty_in_scope_provider_and_reads_dict_model_entry(
        self, organization, workspace, auth_client, gateway_chat_post
    ):
        _provider(
            organization,
            "empty-first",
            [],
            workspace=None,
            created_at=_utc(10),
        )
        _provider(
            organization,
            "dict-second",
            [{"name": "dict-entry-model"}],
            workspace=workspace,
            created_at=_utc(11),
        )

        response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["model"] == "dict-entry-model"

    @pytest.mark.parametrize(
        ("role", "expected_status", "expected_model"),
        [
            ("member", status.HTTP_400_BAD_REQUEST, None),
            ("admin", status.HTTP_200_OK, "other-ws-model"),
        ],
    )
    def test_request_without_workspace_follows_shared_scope_rule(
        self,
        organization,
        other_workspace,
        gateway_chat_post,
        role,
        expected_status,
        expected_model,
    ):
        _provider(
            organization,
            "other-ws-shared",
            ["other-ws-model"],
            workspace=other_workspace,
            created_at=_utc(9),
        )
        _provider(
            organization,
            "org-shared",
            ["org-shared-model"],
            workspace=None,
            created_at=_utc(10),
        )
        user = _org_user(organization, role)

        response = _post_playground_without_workspace(user, organization)

        assert response.status_code == expected_status, response.data
        if expected_model is None:
            gateway_chat_post.assert_not_called()
        else:
            assert response.data["result"]["model"] == expected_model
            gateway_chat_post.assert_called_once()

    def test_database_error_during_lookup_returns_bad_request(
        self, auth_client, gateway_chat_post
    ):
        with patch(
            "agentcc.views.gateway._providers_in_scope",
            side_effect=DatabaseError("db-secret-detail"),
        ):
            response = auth_client.post(PLAYGROUND_URL, BODY, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "db-secret-detail" not in str(response.data)
        gateway_chat_post.assert_not_called()
