"""Tests ensuring read-only Viewers cannot mint or modify AI Gateway API keys."""

import uuid

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import User
from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccAPIKey
from agentcc.views.api_key import AgentccAPIKeyViewSet
from tfc.permissions.rbac import IsNotViewer


@pytest.mark.parametrize(
    "action",
    ["create", "update", "partial_update", "destroy", "revoke", "sync"],
)
def test_mutating_actions_deny_viewers(action):
    view = AgentccAPIKeyViewSet()
    view.action = action
    perms = [type(p) for p in view.get_permissions()]
    assert IsNotViewer in perms
    if action == "create":
        assert RefusesSupportSession in perms


@pytest.mark.parametrize("action", ["list", "retrieve"])
def test_read_actions_remain_accessible(action):
    view = AgentccAPIKeyViewSet()
    view.action = action
    perms = [type(p) for p in view.get_permissions()]
    assert IsNotViewer not in perms


@pytest.mark.django_db
def test_viewer_post_create_returns_403_behavioural(organization, workspace):
    viewer = User.objects.create_user(
        email=f"viewer-{uuid.uuid4().hex[:8]}@example.com",
        password="TestPass123!",
        organization=organization,
        organization_role="Viewer",
    )

    factory = APIRequestFactory()
    request = factory.post(
        "/agentcc/api-keys/",
        {"name": "viewer-blocked-key"},
        format="json",
    )
    force_authenticate(request, user=viewer)
    view = AgentccAPIKeyViewSet.as_view({"post": "create"})
    response = view(request)

    assert response.status_code == 403
    assert not AgentccAPIKey.objects.filter(name="viewer-blocked-key").exists()
