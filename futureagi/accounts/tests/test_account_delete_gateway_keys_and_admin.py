"""Tests for cross-org gateway key revocation on account deletion, concurrent
key provisioning refusal, ProtectedError rollback on full removal, and
OrganizationMembershipAdmin workspace deactivation."""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.db.models.deletion import ProtectedError
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.admin import OrganizationMembershipAdmin
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views.workspace_management import DeleteUserAPIView, ManageTeamView
from agentcc.models.api_key import AgentccAPIKey
from agentcc.services.auth_bridge import provision_key
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _make_org_ws(suffix: str):
    org = Organization.objects.create(name=f"Org-{suffix}-{uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name=f"WS-{suffix}", organization=org, is_active=True)
    return org, ws


def _make_user(org, email: str, *, org_level=Level.MEMBER, org_role="Member"):
    user = User.objects.create(
        email=email,
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    om = OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    return user, om


def test_delete_user_revokes_gateway_keys_across_all_organizations():
    """Deleting a user from one org marks ACTIVE gateway keys in every org REVOKED
    so no ACTIVE gateway key is left behind with user=None."""
    org1, ws1 = _make_org_ws("one")
    org2, _ws2 = _make_org_ws("two")
    owner, _owner_om = _make_user(
        org1,
        "owner-gw@example.com",
        org_level=Level.OWNER,
        org_role=OrganizationRoles.OWNER,
    )
    target, target_om = _make_user(org1, "target-gw@example.com")
    WorkspaceMembership.no_workspace_objects.create(
        user=target,
        organization_membership=target_om,
        workspace=ws1,
        level=Level.MEMBER,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    key_org1 = AgentccAPIKey.no_workspace_objects.create(
        organization=org1,
        user=target,
        gateway_key_id=f"gw-k1-{uuid.uuid4().hex[:8]}",
        key_prefix="fi_k1",
        name="Key Org 1",
        status=AgentccAPIKey.ACTIVE,
    )
    key_org2 = AgentccAPIKey.no_workspace_objects.create(
        organization=org2,
        user=target,
        gateway_key_id=f"gw-k2-{uuid.uuid4().hex[:8]}",
        key_prefix="fi_k2",
        name="Key Org 2",
        status=AgentccAPIKey.ACTIVE,
    )

    factory = APIRequestFactory()
    request = factory.post(
        "/accounts/delete-users/",
        {"user_id": str(target.id)},
        format="json",
    )
    force_authenticate(request, user=owner)

    with (
        patch(
            "accounts.views.workspace_management.get_current_workspace",
            return_value=None,
        ),
        patch("accounts.views.workspace_management.clear_user_redis_cache"),
        patch(
            "agentcc.services.auth_bridge.revoke_gateway_key_best_effort"
        ) as mock_revoke,
        patch(
            "accounts.views.workspace_management.DeleteUserAPIView.permission_classes",
            [],
        ),
    ):
        response = DeleteUserAPIView.as_view()(request)

    assert response.status_code == 200
    assert not User.objects.filter(pk=target.pk).exists()
    key_org1.refresh_from_db()
    key_org2.refresh_from_db()
    assert key_org1.status == AgentccAPIKey.REVOKED
    assert key_org2.status == AgentccAPIKey.REVOKED
    assert key_org1.user_id is None
    assert key_org2.user_id is None
    assert not AgentccAPIKey._base_manager.filter(
        pk__in=[key_org1.pk, key_org2.pk], status=AgentccAPIKey.ACTIVE
    ).exists()
    assert mock_revoke.call_count <= 2


def test_provision_key_refuses_deleted_user_and_compensates_gateway():
    """If the user row is deleted while provision_key is running, provision_key
    refuses to persist an ACTIVE key and disables the gateway key."""
    org, _ws = _make_org_ws("race")
    target, _om = _make_user(org, "race-user@example.com")
    fake_client = MagicMock()

    def create_key_while_user_deleted(**_kwargs):
        User.objects.filter(pk=target.pk).delete()
        return {
            "id": f"gw-race-{uuid.uuid4().hex[:8]}",
            "key": "fi_raw_secret_key",
            "key_prefix": "fi_raw",
            "models": [],
            "providers": [],
        }

    fake_client.create_key.side_effect = create_key_while_user_deleted

    with (
        patch(
            "agentcc.services.auth_bridge.get_gateway_client", return_value=fake_client
        ),
        patch(
            "agentcc.services.auth_bridge._compensating_disable_gateway_key"
        ) as mock_comp,
    ):
        with pytest.raises(ValueError, match="inactive or deleted"):
            provision_key(name="RaceKey", user=target, organization=org)

    mock_comp.assert_called_once()
    assert not AgentccAPIKey._base_manager.filter(name="RaceKey").exists()


def test_team_members_full_delete_rolls_back_and_returns_400_on_protected_error():
    """A ProtectedError on member.delete() rolls back workspace deactivation
    and answers 400."""
    org, ws1 = _make_org_ws("prot")
    owner, _owner_om = _make_user(
        org,
        "owner-prot@example.com",
        org_level=Level.OWNER,
        org_role=OrganizationRoles.OWNER,
    )
    target, target_om = _make_user(org, "target-prot@example.com")
    wm = WorkspaceMembership.no_workspace_objects.create(
        user=target,
        organization_membership=target_om,
        workspace=ws1,
        level=Level.MEMBER,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    factory = APIRequestFactory()
    request = factory.delete(f"/accounts/team-members/{target.id}/")
    force_authenticate(request, user=owner)

    with (
        patch.object(
            User,
            "delete",
            side_effect=ProtectedError("protected records", set()),
        ),
        patch(
            "accounts.views.workspace_management.ManageTeamView.permission_classes",
            [],
        ),
    ):
        response = ManageTeamView.as_view()(request, member_id=str(target.id))

    assert response.status_code == 400
    wm.refresh_from_db()
    assert wm.is_active is True


def test_org_membership_admin_deactivating_turns_off_workspace_memberships():
    """Staff setting is_active=False in OrganizationMembershipAdmin also turns
    off active WorkspaceMembership rows in the same transaction."""
    org, ws1 = _make_org_ws("adm")
    user, om = _make_user(org, "adm-member@example.com")
    wm = WorkspaceMembership.no_workspace_objects.create(
        user=user,
        organization_membership=om,
        workspace=ws1,
        level=Level.MEMBER,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    model_admin = OrganizationMembershipAdmin(OrganizationMembership, AdminSite())
    om.is_active = False
    form = MagicMock()
    form.changed_data = ["is_active"]

    model_admin.save_model(request=MagicMock(), obj=om, form=form, change=True)

    om.refresh_from_db()
    wm.refresh_from_db()
    assert om.is_active is False
    assert wm.is_active is False
