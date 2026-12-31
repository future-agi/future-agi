"""Observability provider writes reject support sessions."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.observability_provider import (
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.api]

PROVIDERS_PATH = "/tracer/observability-provider/"


def _support_client(user, workspace):
    access = start_sos_session(user, source="observability-provider-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _provider(organization, workspace, project):
    return ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.RETELL,
        organization=organization,
        workspace=workspace,
        metadata={"assistant_id": "saved-assistant"},
    )


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@patch("tracer.views.observability_provider.ObservabilityService.verify_api_key")
@patch("tracer.views.observability_provider.ObservabilityService.verify_assistant_id")
@pytest.mark.parametrize(
    "method, body",
    [
        pytest.param("patch", {"enabled": False}, id="partial-update"),
        pytest.param("put", {"enabled": False}, id="update"),
        pytest.param("delete", None, id="destroy"),
    ],
)
def test_support_session_cannot_change_provider(
    verify_assistant_id,
    verify_api_key,
    method,
    body,
    user,
    organization,
    workspace,
    observe_project,
):
    provider = _provider(organization, workspace, observe_project)
    provider_path = f"{PROVIDERS_PATH}{provider.id}/"
    provider_count = ObservabilityProvider.no_workspace_objects.filter(
        organization=organization
    ).count()
    project_count = Project.no_workspace_objects.filter(
        organization=organization
    ).count()

    client = _support_client(user, workspace)
    if body is None:
        response = getattr(client, method)(provider_path)
    else:
        response = getattr(client, method)(provider_path, body, format="json")

    _assert_refused(response)
    verify_api_key.assert_not_called()
    verify_assistant_id.assert_not_called()
    assert (
        ObservabilityProvider.no_workspace_objects.filter(
            organization=organization
        ).count()
        == provider_count
    )
    assert (
        Project.no_workspace_objects.filter(organization=organization).count()
        == project_count
    )
    provider.refresh_from_db()
    assert provider.enabled is True
    assert provider.deleted is False
    assert provider.metadata == {"assistant_id": "saved-assistant"}


def test_support_session_cannot_create_provider(user, organization, workspace):
    provider_count = ObservabilityProvider.no_workspace_objects.filter(
        organization=organization
    ).count()
    project_count = Project.no_workspace_objects.filter(
        organization=organization
    ).count()

    with patch(
        "tracer.views.observability_provider.get_or_create_project"
    ) as get_or_create_project:
        response = _support_client(user, workspace).post(
            PROVIDERS_PATH,
            {
                "project_name": "support-created-provider",
                "provider": ProviderChoices.RETELL,
                "enabled": False,
                "metadata": {"assistant_id": "support-assistant"},
            },
            format="json",
        )

    _assert_refused(response)
    get_or_create_project.assert_not_called()
    assert (
        ObservabilityProvider.no_workspace_objects.filter(
            organization=organization
        ).count()
        == provider_count
    )
    assert (
        Project.no_workspace_objects.filter(organization=organization).count()
        == project_count
    )


def test_support_session_cannot_verify_provider_credentials(user, workspace):
    verify_calls = []

    with (
        patch(
            "tracer.views.observability_provider.resolve_stored_api_key",
            side_effect=lambda **kwargs: verify_calls.append(("resolve", kwargs)),
        ) as resolve_stored_api_key,
        patch(
            "tracer.views.observability_provider.ObservabilityService.verify_api_key",
            side_effect=lambda **kwargs: verify_calls.append(("api_key", kwargs)),
        ) as verify_api_key,
        patch(
            "tracer.views.observability_provider."
            "ObservabilityService.verify_assistant_id",
            side_effect=lambda **kwargs: verify_calls.append(("assistant_id", kwargs)),
        ) as verify_assistant_id,
    ):
        client = _support_client(user, workspace)
        api_key_response = client.post(
            f"{PROVIDERS_PATH}verify_api_key/",
            {"provider": ProviderChoices.RETELL, "api_key": "****"},
            format="json",
        )
        assistant_response = client.post(
            f"{PROVIDERS_PATH}verify_assistant_id/",
            {
                "provider": ProviderChoices.RETELL,
                "api_key": "****",
                "assistant_id": "assistant-support",
            },
            format="json",
        )

    _assert_refused(api_key_response)
    _assert_refused(assistant_response)
    resolve_stored_api_key.assert_not_called()
    verify_api_key.assert_not_called()
    verify_assistant_id.assert_not_called()
    assert verify_calls == []


def test_support_session_can_read_provider(
    user, organization, workspace, observe_project
):
    provider = _provider(organization, workspace, observe_project)
    client = _support_client(user, workspace)

    listed = client.get(PROVIDERS_PATH)
    retrieved = client.get(f"{PROVIDERS_PATH}{provider.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert retrieved.status_code == status.HTTP_200_OK, retrieved.content


@pytest.mark.parametrize(
    "role_config",
    [
        pytest.param(
            {
                "org_role": OrganizationRoles.MEMBER,
                "org_level": Level.MEMBER,
                "ws_role": OrganizationRoles.WORKSPACE_MEMBER,
                "ws_level": Level.WORKSPACE_MEMBER,
            },
            id="member",
        ),
        pytest.param(
            {
                "org_role": OrganizationRoles.ADMIN,
                "org_level": Level.ADMIN,
                "ws_role": OrganizationRoles.WORKSPACE_ADMIN,
                "ws_level": Level.WORKSPACE_ADMIN,
            },
            id="admin",
        ),
    ],
)
def test_real_sign_in_member_and_admin_can_create_provider(
    role_config, organization, workspace
):
    caller = _make_workspace_user(
        organization,
        workspace,
        prefix="observability-provider-sign-in",
        **role_config,
    )

    response = sign_in(caller, workspace=workspace).post(
        PROVIDERS_PATH,
        {
            "project_name": f"signed-in-{caller.id}",
            "provider": ProviderChoices.RETELL,
            "enabled": False,
            "metadata": {"assistant_id": "member-admin-assistant"},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    created_id = response.json()["result"]["id"]
    assert ObservabilityProvider.no_workspace_objects.filter(
        pk=created_id,
        organization=organization,
        deleted=False,
    ).exists()
