"""Tests for workspace-create key refusal ordering and org-selection/invite guards."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.permissions import RefuseOrgApiKeyChanges, refuse_org_api_key_change
from accounts.views.organization_selection import _selection_write_refusal
from accounts.views.workspace import WorkspaceManagementView


def test_workspace_create_with_emails_refuses_org_key_before_name_and_role_checks():
    """Org API keys inviting members on workspace create are refused before role/name checks."""
    view = WorkspaceManagementView()
    request = SimpleNamespace(
        validated_data={"name": "", "emails": ["invitee@example.com"]},
        user=SimpleNamespace(pk="user-1"),
        org_api_key=SimpleNamespace(id="key-1", workspace_id=None),
        auth="fi-org-key",
    )

    with patch("accounts.views.workspace.resolve_org") as mock_resolve_org:
        with pytest.raises(PermissionDenied) as exc_info:
            view.post.__wrapped__.__wrapped__(view, request)
        assert RefuseOrgApiKeyChanges.message in str(exc_info.value)
        mock_resolve_org.assert_not_called()


@pytest.mark.parametrize(
    "auth_mode",
    ["langfuse_basic", "mcp_executor"],
)
def test_refuse_org_api_key_change_blocks_langfuse_basic_and_mcp_executor(auth_mode):
    """Langfuse Basic and MCP-executor org keys are refused on member-change paths."""
    request = SimpleNamespace(
        org_api_key=SimpleNamespace(
            id=f"key-{auth_mode}",
            key_type=auth_mode,
            workspace_id=None,
        ),
        auth=f"{auth_mode}-token",
    )
    with pytest.raises(PermissionDenied) as exc_info:
        refuse_org_api_key_change(request)
    assert RefuseOrgApiKeyChanges.message in str(exc_info.value)


def test_selection_write_refusal_blocks_read_only_support_session():
    """Read-only support sessions cannot mutate saved organization selection."""
    request = SimpleNamespace(org_api_key=None, user=SimpleNamespace(id="user-1"))
    with (
        patch("accounts.authentication.is_support_session", return_value=True),
        patch(
            "accounts.views.organization_selection.credential_organization_id",
            return_value=None,
        ),
    ):
        refusal = _selection_write_refusal(request, "org-1")
    assert refusal is not None
    assert "Read-only" in refusal


def test_rbac_get_members_excludes_pending_invites_case_insensitively():
    """Dual-written active memberships are excluded case-insensitively when a pending invite exists."""
    from accounts.views.rbac_views import MemberListAPIView

    view = MemberListAPIView()
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.select_related.return_value = qs
    qs.order_by.return_value = qs
    qs.alias.return_value = qs
    qs.exclude.return_value = []

    with (
        patch(
            "accounts.views.rbac_views.OrganizationMembership.all_objects"
        ) as mock_mgr,
        patch(
            "accounts.views.rbac_views.WorkspaceMembership.no_workspace_objects"
        ) as mock_ws_mgr,
    ):
        mock_mgr.filter.return_value = qs
        mock_ws_mgr.filter.return_value.select_related.return_value = []
        result = view._get_members(
            organization=SimpleNamespace(id="org-1"),
            exclude_emails={"Alice@Example.com"},
        )

    assert result == []
    qs.alias.assert_called_once()
    qs.exclude.assert_called_once_with(_user_email_lower__in={"alice@example.com"})
