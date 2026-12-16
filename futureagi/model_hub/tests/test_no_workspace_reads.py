"""Custom model and provider key reads from a request that resolved an
organization but no workspace.

Without a workspace, a member lists none of the organization's custom models
or provider keys. Organization Admins and Owners list those of every
workspace. A request with a workspace lists that workspace's rows.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.views.custom_model import CustomAIModelListView, _api_key_queryset
from model_hub.views.run_prompt import ApiKeyViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Synthetic {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with access to ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"model-scope-{uuid.uuid4().hex[:8]}@example.invalid",
        password="Synthetic-scope-password-1",
        name="Synthetic Scope User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _get(view, path, user, organization, workspace):
    """GET ``view`` as authentication leaves a request: this organization and
    workspace on the request and in the request context."""
    clear_workspace_context()
    request = APIRequestFactory().get(path)
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        return view(request)
    finally:
        clear_workspace_context()


def _models(user, organization, workspace):
    return _get(
        CustomAIModelListView.as_view(),
        "/model-hub/custom-models/list/",
        user,
        organization,
        workspace,
    )


def _keys(user, organization, workspace):
    return _get(
        ApiKeyViewSet.as_view({"get": "list"}),
        "/model-hub/api-keys/",
        user,
        organization,
        workspace,
    )


def _ids(response):
    return {str(row["id"]) for row in response.data["results"]}


def _custom_model_key_ids(user, organization, workspace):
    """Provider keys the custom model pages read for this request."""
    clear_workspace_context()
    request = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=workspace,
    )
    return {str(key.id) for key in _api_key_queryset(request)}


def _custom_model(organization, workspace, creator, label, *, provider):
    return CustomAIModel.no_workspace_objects.create(
        user_model_id=f"synthetic-model-{label}-{uuid.uuid4().hex[:8]}",
        provider=provider,
        input_token_cost=0.001,
        output_token_cost=0.002,
        organization=organization,
        workspace=workspace,
        user=creator,
        key_config={"key": f"synthetic-model-key-{label}"},
    )


def _provider_key(organization, workspace, creator, label, *, provider):
    return ApiKey.no_workspace_objects.create(
        provider=provider,
        organization=organization,
        workspace=workspace,
        key=f"sk-synthetic-provider-key-{label}",
        user=creator,
    )


@pytest.fixture
def scope(organization, user):
    """Two workspaces of one organization, a custom model and a provider key
    with distinct providers in each, and three users of the organization."""
    workspace_a = _workspace(organization, user, "Model A")
    workspace_b = _workspace(organization, user, "Model B")
    return SimpleNamespace(
        org=organization,
        b=workspace_b,
        model_a=_custom_model(organization, workspace_a, user, "a", provider="openai"),
        model_b=_custom_model(
            organization, workspace_b, user, "b", provider="anthropic"
        ),
        key_a=_provider_key(organization, workspace_a, user, "a", provider="openai"),
        key_b=_provider_key(organization, workspace_b, user, "b", provider="anthropic"),
        member=_org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER),
        member_of_b=_org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (workspace_b,),
        ),
        admin=_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN),
    )


def test_member_without_workspace_lists_no_models_or_keys(scope):
    models = _models(scope.member, scope.org, None)
    keys = _keys(scope.member, scope.org, None)

    assert models.status_code == status.HTTP_200_OK
    assert models.data["results"] == []
    assert keys.status_code == status.HTTP_200_OK
    assert keys.data["results"] == []


def test_admin_without_workspace_lists_models_and_keys_of_every_workspace(scope):
    models = _models(scope.admin, scope.org, None)
    keys = _keys(scope.admin, scope.org, None)

    assert models.status_code == status.HTTP_200_OK
    assert {str(scope.model_a.id), str(scope.model_b.id)} <= _ids(models)
    assert keys.status_code == status.HTTP_200_OK
    assert {str(scope.key_a.id), str(scope.key_b.id)} <= _ids(keys)


def test_member_with_workspace_lists_only_that_workspace(scope):
    models = _models(scope.member_of_b, scope.org, scope.b)
    keys = _keys(scope.member_of_b, scope.org, scope.b)

    assert models.status_code == status.HTTP_200_OK
    model_ids = _ids(models)
    assert str(scope.model_b.id) in model_ids
    assert str(scope.model_a.id) not in model_ids
    assert keys.status_code == status.HTTP_200_OK
    key_ids = _ids(keys)
    assert str(scope.key_b.id) in key_ids
    assert str(scope.key_a.id) not in key_ids


def test_custom_model_provider_keys_follow_the_same_rule(scope):
    key_a, key_b = str(scope.key_a.id), str(scope.key_b.id)
    assert scope.model_a.provider != scope.model_b.provider
    assert scope.key_a.provider != scope.key_b.provider

    member = _custom_model_key_ids(scope.member, scope.org, None)
    admin = _custom_model_key_ids(scope.admin, scope.org, None)
    member_of_b = _custom_model_key_ids(scope.member_of_b, scope.org, scope.b)

    assert member == set()
    assert {key_a, key_b} <= admin
    assert key_b in member_of_b
    assert key_a not in member_of_b
