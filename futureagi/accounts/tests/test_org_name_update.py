from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from accounts.models.workspace import OrganizationRoles
from accounts.views.workspace_management import ManageTeamView


def test_manage_team_org_name_updates_both_name_and_display_name():
    organization = SimpleNamespace(
        id=42,
        name="Old Org",
        display_name="Old Org",
        is_new=True,
        save=MagicMock(),
    )
    default_workspace = SimpleNamespace(
        id=101,
        name="default",
        display_name="Default Workspace",
        description="",
        is_default=True,
    )
    request = SimpleNamespace(
        validated_data={"org_name": "Acme Labs"},
        user=SimpleNamespace(id=7),
        organization=organization,
    )

    membership_qs = MagicMock()
    membership_qs.values_list.return_value = [7]
    user_qs = MagicMock()
    user_qs.count.return_value = 1

    view = ManageTeamView()
    with (
        patch(
            "accounts.views.workspace_management.resolve_org",
            return_value=organization,
        ),
        patch(
            "accounts.views.workspace_management.resolve_org_role",
            return_value=OrganizationRoles.OWNER,
        ),
        patch(
            "accounts.views.workspace_management.OrganizationSubscription",
            None,
        ),
        patch(
            "accounts.views.workspace_management.Workspace.objects.get",
            return_value=default_workspace,
        ),
        patch(
            "accounts.views.workspace_management.OrganizationMembership.no_workspace_objects.filter",
            return_value=membership_qs,
        ),
        patch(
            "accounts.views.workspace_management.User.objects.filter",
            return_value=user_qs,
        ),
        patch(
            "accounts.views.workspace_management.log_and_deduct_cost_for_resource_request",
            None,
        ),
        patch(
            "accounts.views.workspace_management.mixpanel_tracker.update_org_details"
        ) as track_mock,
    ):
        response = ManageTeamView.post.__wrapped__(view, request)

    assert response.status_code == 201
    assert organization.name == "Acme Labs"
    assert organization.display_name == "Acme Labs"
    assert organization.is_new is False
    organization.save.assert_called_once()
    track_mock.assert_called_once()


def test_fresh_install_blank_org_name_sets_both_name_and_display_name():
    """OME-1777 AC4: On a fresh install where org starts blank/default,
    ManageTeamView.post persists submitted org_name to both name and display_name."""
    organization = SimpleNamespace(
        id=99,
        name="",
        display_name="",
        is_new=True,
        save=MagicMock(),
    )
    default_workspace = SimpleNamespace(
        id=202,
        name="default",
        display_name="Default Workspace",
        description="",
        is_default=True,
    )
    request = SimpleNamespace(
        validated_data={"org_name": "Fresh Install Org", "members": []},
        user=SimpleNamespace(id=11),
        organization=organization,
    )

    membership_qs = MagicMock()
    membership_qs.values_list.return_value = [11]
    user_qs = MagicMock()
    user_qs.count.return_value = 1

    view = ManageTeamView()
    with (
        patch(
            "accounts.views.workspace_management.resolve_org",
            return_value=organization,
        ),
        patch(
            "accounts.views.workspace_management.resolve_org_role",
            return_value=OrganizationRoles.OWNER,
        ),
        patch(
            "accounts.views.workspace_management.OrganizationSubscription",
            None,
        ),
        patch(
            "accounts.views.workspace_management.Workspace.objects.get",
            return_value=default_workspace,
        ),
        patch(
            "accounts.views.workspace_management.OrganizationMembership.no_workspace_objects.filter",
            return_value=membership_qs,
        ),
        patch(
            "accounts.views.workspace_management.User.objects.filter",
            return_value=user_qs,
        ),
        patch(
            "accounts.views.workspace_management.log_and_deduct_cost_for_resource_request",
            None,
        ),
        patch(
            "accounts.views.workspace_management.mixpanel_tracker.update_org_details"
        ),
    ):
        response = ManageTeamView.post.__wrapped__(view, request)

    assert response.status_code == 201
    assert organization.name == "Fresh Install Org"
    assert organization.display_name == "Fresh Install Org"
    assert organization.is_new is False
    organization.save.assert_called_once()
