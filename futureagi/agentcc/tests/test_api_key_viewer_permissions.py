"""Tests ensuring read-only Viewers cannot mint or modify AI Gateway API keys."""

import pytest

from accounts.permissions import RefusesSupportSession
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
