"""Regression tests for member removal session retirement, locked workspace
removal authority re-checks, and pending invite workspace role updates."""

from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    update_member_role,
)
from accounts.utils import lock_account_and_membership as real_lock
from accounts.views.workspace_management import clear_user_redis_cache
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context


def _make_member(organization, email, *, org_level=Level.MEMBER, is_active=True):
    user = User.objects.create_user(
        email=email,
        password="test-password-123!",
        name=email.split("@")[0],
        organization=organization,
        organization_role=Level.to_org_string(org_level),
        is_active=True,
    )
    org_mem = OrganizationMembership.objects.create(
        user=user,
        organization=organization,
        role=Level.to_org_string(org_level),
        level=org_level,
        is_active=is_active,
    )
    return user, org_mem


def _add_ws(
    user,
    org_mem,
    workspace,
    *,
    ws_level=Level.WORKSPACE_MEMBER,
    is_active=True,
    deleted=False,
):
    return WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        organization_membership=org_mem,
        is_active=is_active,
        deleted=deleted,
        deleted_at=timezone.now() if deleted else None,
    )


def _client_for(actor, organization, workspace):
    client = APIClient()
    client.force_authenticate(user=actor)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.mark.django_db
class TestSessionRetirementWhenCacheUnavailable:
    def test_clear_user_redis_cache_retires_db_tokens_even_when_cache_fails(
        self, organization
    ):
        set_workspace_context(organization=organization)
        member, _ = _make_member(organization, "cache-down-member@example.com")
        access = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        refresh = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
            last_used_at=timezone.now(),
        )

        with (
            patch(
                "accounts.views.workspace_management.cache.delete",
                side_effect=ConnectionError("session cache unavailable"),
            ),
            patch("sockets.membership.revalidate_user_sockets") as revalidate_mock,
        ):
            result = clear_user_redis_cache(member.id)

        assert result is False
        access.refresh_from_db()
        refresh.refresh_from_db()
        assert access.is_active is False
        assert refresh.is_active is False
        revalidate_mock.assert_called_once_with(member.id)


@pytest.mark.django_db
class TestWorkspaceRemovalAuthorityUnderLock:
    def _setup_two_workspaces(self, organization):
        set_workspace_context(organization=organization)
        ws1, _ = Workspace.objects.get_or_create(
            organization=organization,
            is_default=True,
            defaults={"name": "Default Workspace"},
        )
        ws2 = Workspace.objects.create(
            organization=organization,
            name="Second Workspace",
            is_default=False,
        )
        actor, actor_org_mem = _make_member(
            organization, "ws-admin-actor@example.com", org_level=Level.MEMBER
        )
        _add_ws(actor, actor_org_mem, ws1, ws_level=Level.WORKSPACE_ADMIN)

        target, target_org_mem = _make_member(
            organization, "ws-target-member@example.com", org_level=Level.VIEWER
        )
        _add_ws(target, target_org_mem, ws1, ws_level=Level.WORKSPACE_MEMBER)
        _add_ws(target, target_org_mem, ws2, ws_level=Level.WORKSPACE_MEMBER)
        return ws1, ws2, actor, target

    def test_managed_workspace_removal_rechecks_actor_authority_under_lock(
        self, organization
    ):
        ws1, _ws2, actor, target = self._setup_two_workspaces(organization)
        client = _client_for(actor, organization, ws1)

        def _demote_actor_before_lock(org, target_user, **kwargs):
            WorkspaceMembership._base_manager.filter(user=actor, workspace=ws1).update(
                level=Level.WORKSPACE_MEMBER,
                role=OrganizationRoles.WORKSPACE_MEMBER,
            )
            return real_lock(org, target_user, **kwargs)

        with patch(
            "accounts.views.rbac_views.lock_account_and_membership",
            side_effect=_demote_actor_before_lock,
        ):
            resp = client.delete(
                "/accounts/organization/members/remove/",
                {"user_id": str(target.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        row = WorkspaceMembership._base_manager.get(user=target, workspace=ws1)
        assert row.is_active is True

    def test_workspace_member_view_removal_rechecks_actor_authority_under_lock(
        self, organization
    ):
        ws1, _ws2, actor, target = self._setup_two_workspaces(organization)
        client = _client_for(actor, organization, ws1)

        def _demote_actor_before_lock(org, target_user, **kwargs):
            WorkspaceMembership._base_manager.filter(user=actor, workspace=ws1).update(
                level=Level.WORKSPACE_MEMBER,
                role=OrganizationRoles.WORKSPACE_MEMBER,
            )
            return real_lock(org, target_user, **kwargs)

        with patch(
            "accounts.views.workspace.lock_account_and_membership",
            side_effect=_demote_actor_before_lock,
        ):
            resp = client.delete(f"/accounts/workspaces/{ws1.id}/members/{target.id}/")

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        row = WorkspaceMembership._base_manager.get(user=target, workspace=ws1)
        assert row.is_active is True

    def test_workspace_member_remove_api_view_takes_locks_and_rechecks_authority(
        self, organization
    ):
        ws1, _ws2, actor, target = self._setup_two_workspaces(organization)
        client = _client_for(actor, organization, ws1)
        lock_calls = []

        def _demote_actor_before_lock(org, target_user, **kwargs):
            lock_calls.append(target_user.pk)
            WorkspaceMembership._base_manager.filter(user=actor, workspace=ws1).update(
                level=Level.WORKSPACE_MEMBER,
                role=OrganizationRoles.WORKSPACE_MEMBER,
            )
            return real_lock(org, target_user, **kwargs)

        with patch(
            "accounts.views.rbac_views.lock_account_and_membership",
            side_effect=_demote_actor_before_lock,
        ):
            resp = client.delete(
                f"/accounts/workspace/{ws1.id}/members/remove/",
                {"user_id": str(target.id)},
                format="json",
            )

        assert lock_calls == [target.pk]
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert WorkspaceMembership._base_manager.filter(
            user=target, workspace=ws1, is_active=True
        ).exists()


@pytest.mark.django_db
class TestWorkspaceRoleChangeDoesNotRestoreRevokedInviteGrant:
    def test_workspace_role_change_refuses_revoked_invite_workspace(self, organization):
        set_workspace_context(organization=organization)
        ws_kept, _ = Workspace.objects.get_or_create(
            organization=organization,
            is_default=True,
            defaults={"name": "Default Workspace"},
        )
        ws_revoked = Workspace.objects.create(
            organization=organization,
            name="Revoked Workspace",
            is_default=False,
        )

        admin, _ = _make_member(
            organization, "org-admin-invite@example.com", org_level=Level.ADMIN
        )
        invitee, invitee_org_mem = _make_member(
            organization,
            "pending-invitee@example.com",
            org_level=Level.MEMBER,
            is_active=False,
        )
        _add_ws(
            invitee,
            invitee_org_mem,
            ws_kept,
            ws_level=Level.WORKSPACE_VIEWER,
            is_active=False,
        )
        _add_ws(
            invitee,
            invitee_org_mem,
            ws_revoked,
            ws_level=Level.WORKSPACE_MEMBER,
            is_active=False,
            deleted=True,
        )

        invite = OrganizationInvite.objects.create(
            organization=organization,
            invited_by=admin,
            target_email=invitee.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
            workspace_access=[
                {"workspace_id": str(ws_kept.id), "level": Level.WORKSPACE_VIEWER}
            ],
        )

        with pytest.raises(MemberRoleUpdateError) as exc_info:
            update_member_role(
                organization=organization,
                actor=admin,
                target_user_id=invitee.id,
                ws_level=Level.WORKSPACE_MEMBER,
                workspace_id=ws_revoked.id,
            )

        assert exc_info.value.code == "WS_MEMBER_NOT_FOUND"
        revoked_row = WorkspaceMembership._base_manager.get(
            user=invitee, workspace=ws_revoked
        )
        assert revoked_row.is_active is False
        assert revoked_row.deleted is True

        # Updating a workspace still present on the pending invite updates the
        # invite grant without prematurely activating the waiting seat.
        changes = update_member_role(
            organization=organization,
            actor=admin,
            target_user_id=invitee.id,
            ws_level=Level.WORKSPACE_MEMBER,
            workspace_id=ws_kept.id,
        )
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(ws_kept.id), "level": Level.WORKSPACE_MEMBER}
        ]
        kept_row = WorkspaceMembership._base_manager.get(
            user=invitee, workspace=ws_kept
        )
        assert kept_row.is_active is False
        assert kept_row.level == Level.WORKSPACE_MEMBER


@pytest.mark.django_db
class TestManageTeamRemovalLocksAndGatewayKeyVisibility:
    def test_manage_team_full_removal_takes_locks_atomically(self, organization):
        set_workspace_context(organization=organization)
        ws, _ = Workspace.objects.get_or_create(
            organization=organization,
            is_default=True,
            defaults={"name": "Default Workspace"},
        )
        owner, owner_org_mem = _make_member(
            organization, "team-owner@example.com", org_level=Level.OWNER
        )
        _add_ws(owner, owner_org_mem, ws, ws_level=Level.WORKSPACE_ADMIN)

        target, target_org_mem = _make_member(
            organization, "team-target@example.com", org_level=Level.MEMBER
        )
        _add_ws(target, target_org_mem, ws, ws_level=Level.WORKSPACE_MEMBER)

        client = _client_for(owner, organization, ws)
        lock_calls = []

        def _spy_lock(org, target_user, **kwargs):
            lock_calls.append(target_user.pk)
            return real_lock(org, target_user, **kwargs)

        with patch(
            "accounts.views.workspace_management.lock_account_and_membership",
            side_effect=_spy_lock,
        ):
            resp = client.delete(f"/accounts/team/users/{target.id}/")

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert lock_calls == [target.pk]

    def test_member_removal_returns_created_org_shared_gateway_keys_without_values(
        self, organization
    ):
        from agentcc.models.api_key import AgentccAPIKey

        set_workspace_context(organization=organization)
        ws, _ = Workspace.objects.get_or_create(
            organization=organization,
            is_default=True,
            defaults={"name": "Default Workspace"},
        )
        owner, owner_org_mem = _make_member(
            organization, "gw-owner@example.com", org_level=Level.OWNER
        )
        _add_ws(owner, owner_org_mem, ws, ws_level=Level.WORKSPACE_ADMIN)

        member, member_org_mem = _make_member(
            organization, "gw-creator@example.com", org_level=Level.MEMBER
        )
        _add_ws(member, member_org_mem, ws, ws_level=Level.WORKSPACE_MEMBER)

        active_key = AgentccAPIKey.objects.create(
            organization=organization,
            workspace=ws,
            user=member,
            gateway_key_id="gw_secret_id_active_1",
            key_prefix="fagi_live_",
            key_hash="a" * 64,
            name="Production Gateway Key",
            status=AgentccAPIKey.ACTIVE,
        )
        AgentccAPIKey.objects.create(
            organization=organization,
            workspace=ws,
            user=member,
            gateway_key_id="gw_secret_id_revoked_1",
            key_prefix="fagi_old_",
            key_hash="b" * 64,
            name="Revoked Gateway Key",
            status=AgentccAPIKey.REVOKED,
        )

        client = _client_for(owner, organization, ws)
        resp = client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(member.id)},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        body = resp.json()
        result = body["result"]
        assert result["org_shared_gateway_keys"] == [
            {"id": str(active_key.id), "name": "Production Gateway Key"}
        ]
        serialized = str(body)
        assert "gw_secret_id_active_1" not in serialized
        assert "fagi_live_" not in serialized
        assert ("a" * 64) not in serialized
