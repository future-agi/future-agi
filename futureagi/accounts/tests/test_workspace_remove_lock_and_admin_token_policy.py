"""Regression tests for gateway admin-token enforcement and locked workspace removal."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.test import RequestFactory

from accounts.services.member_role_service import LockedMemberState
from accounts.views.rbac_views import WorkspaceMemberRemoveAPIView
from agentcc.admin_token import PUBLISHED_ADMIN_TOKENS
from agentcc.permissions import IsAdminToken
from tfc.constants.levels import Level

REPO_ROOT = Path(__file__).resolve().parents[3]
STRONG_TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("published", PUBLISHED_ADMIN_TOKENS)
def test_is_admin_token_refuses_published_default_tokens(monkeypatch, published):
    """Published/placeholder gateway admin tokens are denied unless explicitly opted in."""
    monkeypatch.delenv("AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN", raising=False)
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {published}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", published):
        assert IsAdminToken().has_permission(request, None) is False

    monkeypatch.setenv("AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN", "1")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", published):
        assert IsAdminToken().has_permission(request, None) is True


def test_is_admin_token_accepts_strong_random_token(monkeypatch):
    """Strong 32+ char high-entropy gateway admin tokens are accepted without opt-in."""
    monkeypatch.delenv("AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN", raising=False)
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {STRONG_TOKEN}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", STRONG_TOKEN):
        assert IsAdminToken().has_permission(request, None) is True


def test_standalone_compose_has_no_published_gateway_token_defaults():
    """Standalone docker-compose.yml leaves gateway tokens empty for bin/start generation."""
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "local-dev-only-admin-token-replace-me" not in compose_text
    assert "local-dev-only-shared-secret-replace-me" not in compose_text
    assert "AGENTCC_ADMIN_TOKEN: ${AGENTCC_ADMIN_TOKEN:-}" in compose_text
    assert "AGENTCC_CONTROL_PLANE_TOKEN: ${AGENTCC_ADMIN_TOKEN:-}" in compose_text
    assert "AGENTCC_INTERNAL_API_KEY: ${AGENTCC_INTERNAL_API_KEY:-}" in compose_text

    start_script = (REPO_ROOT / "deploy/standalone/bin/start").read_text(
        encoding="utf-8"
    )
    assert 'if [ -z "${AGENTCC_ADMIN_TOKEN:-}" ]; then' in start_script
    assert 'if [ -z "${AGENTCC_INTERNAL_API_KEY:-}" ]; then' in start_script


def test_workspace_member_remove_refuses_caller_demoted_before_lock():
    """WorkspaceMemberRemoveAPIView re-checks caller authority under lock_member_role_rows."""
    org_id = uuid4()
    ws1_id = uuid4()
    ws2_id = uuid4()
    actor_id = uuid4()
    target_id = uuid4()

    org = SimpleNamespace(pk=org_id, id=org_id)
    ws1 = SimpleNamespace(pk=ws1_id, id=ws1_id, organization=org)
    actor = SimpleNamespace(
        pk=actor_id, id=actor_id, organization_id=org_id, organization_role="Member"
    )
    target = SimpleNamespace(
        pk=target_id, id=target_id, organization_id=org_id, organization_role="Member"
    )

    # Under the lock, actor has been concurrently demoted to Member (below WS Admin).
    locked_actor_org = SimpleNamespace(
        user_id=actor_id,
        organization_id=org_id,
        level_or_legacy=Level.MEMBER,
        is_active=True,
        deleted=False,
    )
    locked_actor_ws = SimpleNamespace(
        user_id=actor_id,
        workspace_id=ws1_id,
        level_or_legacy=Level.WORKSPACE_MEMBER,
        is_active=True,
        deleted=False,
    )
    locked_target_org = SimpleNamespace(
        user_id=target_id,
        organization_id=org_id,
        level_or_legacy=Level.MEMBER,
        is_active=True,
        deleted=False,
    )
    target_ws1 = MagicMock(
        user_id=target_id,
        workspace_id=ws1_id,
        level_or_legacy=Level.WORKSPACE_MEMBER,
        is_active=True,
        deleted=False,
    )
    target_ws2 = MagicMock(
        user_id=target_id,
        workspace_id=ws2_id,
        level_or_legacy=Level.WORKSPACE_MEMBER,
        is_active=True,
        deleted=False,
    )

    locked_state = LockedMemberState(
        active_by_id={actor_id: True, target_id: True},
        checked_invite_levels={},
        org_memberships=[locked_actor_org, locked_target_org],
        workspace_seats=[locked_actor_ws, target_ws1, target_ws2],
    )

    request = SimpleNamespace(user=actor, validated_data={"user_id": str(target_id)})

    with (
        patch("accounts.views.rbac_views.resolve_org", return_value=org),
        patch("accounts.views.rbac_views.Workspace.objects.get", return_value=ws1),
        patch(
            "accounts.views.rbac_views.User.objects.filter",
            return_value=SimpleNamespace(first=lambda: target),
        ),
        patch("accounts.views.rbac_views.transaction.atomic") as mock_atomic,
        patch(
            "accounts.views.rbac_views.lock_member_role_rows",
            return_value=locked_state,
        ) as mock_lock,
    ):
        mock_atomic.return_value.__enter__.return_value = None
        mock_atomic.return_value.__exit__.return_value = False
        response = WorkspaceMemberRemoveAPIView.delete.__wrapped__(
            WorkspaceMemberRemoveAPIView(), request, ws1_id
        )

    assert response.status_code == 403
    mock_lock.assert_called_once_with(
        organization=org,
        actor_id=actor_id,
        target_user_id=target_id,
        lock_invites=True,
        lock_seats=True,
    )
    target_ws1.delete.assert_not_called()
