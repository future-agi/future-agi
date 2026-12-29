"""Tests for org-rank enforcement on user deactivation/deletion and per-account
rate limiting on password-reset initiation."""

import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

DEACTIVATE_USER_URL = "/accounts/user/deactivate/"
DELETE_USER_URL = "/accounts/user/delete/"
PASSWORD_RESET_INITIATE_URL = "/accounts/password-reset-initiate/"


def _make_org_and_ws():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"RankOrg-{suffix}")
    ws = Workspace.objects.create(name=f"RankWS-{suffix}", organization=org)
    return org, ws


def _make_user(
    org,
    ws,
    *,
    org_role,
    org_level=None,
    ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    ws_level=Level.WORKSPACE_MEMBER,
    create_org_membership=True,
    create_ws_membership=True,
):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"rank-{suffix}@example.com",
        password="test-password-123!",
        name=f"User {suffix}",
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    if create_org_membership:
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=org,
            role=org_role,
            level=org_level,
            is_active=True,
        )
    if create_ws_membership and ws is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            role=ws_role,
            level=ws_level,
            is_active=True,
        )
    return user


def test_deactivate_user_refuses_admin_deactivating_owner_and_peer_admin():
    org, ws = _make_org_and_ws()
    owner_1 = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    owner_2 = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    admin_actor = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    peer_admin = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    legacy_admin = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        create_org_membership=False,
    )
    member = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )

    client = APIClient()
    client.force_authenticate(user=admin_actor)

    for protected_target in (owner_2, peer_admin, legacy_admin):
        resp = client.post(
            DEACTIVATE_USER_URL,
            {"user_id": str(protected_target.id)},
            format="json",
        )
        assert resp.status_code == 403, resp.data
        protected_target.refresh_from_db()
        assert protected_target.is_active

    # Admin can still deactivate a lower-ranked Member.
    ok_member = client.post(
        DEACTIVATE_USER_URL,
        {"user_id": str(member.id)},
        format="json",
    )
    assert ok_member.status_code == 200, ok_member.data

    # Owner can deactivate an Admin.
    client.force_authenticate(user=owner_1)
    ok_owner = client.post(
        DEACTIVATE_USER_URL,
        {"user_id": str(peer_admin.id)},
        format="json",
    )
    assert ok_owner.status_code == 200, ok_owner.data


def test_delete_user_org_level_refuses_admin_deleting_owner_and_peer_admin():
    org, ws = _make_org_and_ws()
    owner_1 = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    owner_2 = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    admin_actor = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    peer_admin = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    legacy_admin = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        create_org_membership=False,
    )
    member = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )

    client = APIClient()
    client.force_authenticate(user=admin_actor)

    for protected_target in (owner_2, peer_admin, legacy_admin):
        resp = client.post(
            DELETE_USER_URL,
            {"user_id": str(protected_target.id)},
            format="json",
        )
        assert resp.status_code == 403, resp.data
        assert User.objects.filter(pk=protected_target.pk).exists()

    # Admin can delete a lower-ranked Member.
    ok_member = client.post(
        DELETE_USER_URL,
        {"user_id": str(member.id)},
        format="json",
    )
    assert ok_member.status_code == 200, ok_member.data

    # Owner can delete an Admin.
    client.force_authenticate(user=owner_1)
    ok_owner = client.post(
        DELETE_USER_URL,
        {"user_id": str(peer_admin.id)},
        format="json",
    )
    assert ok_owner.status_code == 200, ok_owner.data


def test_delete_user_workspace_level_refuses_admin_removing_owner_or_peer_admin():
    org, ws = _make_org_and_ws()
    owner = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    admin_actor = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    peer_admin = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    client = APIClient()
    client.force_authenticate(user=admin_actor)

    with patch(
        "accounts.views.workspace_management.get_current_workspace", return_value=ws
    ):
        for protected_target in (owner, peer_admin):
            resp = client.post(
                DELETE_USER_URL,
                {"user_id": str(protected_target.id)},
                format="json",
            )
            assert resp.status_code == 403, resp.data
            assert WorkspaceMembership.no_workspace_objects.filter(
                workspace=ws, user=protected_target, is_active=True
            ).exists()


@override_settings(
    PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS=60,
    PASSWORD_RESET_ACCOUNT_DAILY_LIMIT=5,
)
def test_password_reset_per_account_cooldown_suppresses_flood_with_generic_200():
    cache.clear()
    org, ws = _make_org_and_ws()
    user = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )
    client = APIClient()

    with (
        patch("accounts.services.password_reset.email_helper") as mock_email,
        patch("accounts.views.signup.track_mixpanel_event"),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
    ):
        first = client.post(
            PASSWORD_RESET_INITIATE_URL,
            {"email": user.email},
            format="json",
        )
        second = client.post(
            PASSWORD_RESET_INITIATE_URL,
            {"email": user.email},
            format="json",
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["result"]["message"] == second.json()["result"]["message"]
    assert mock_email.call_count == 1
    assert (
        AuthToken.objects.filter(
            user=user, auth_origin=PASSWORD_RESET_ORIGIN, is_active=True
        ).count()
        == 1
    )


@override_settings(
    PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS=0,
    PASSWORD_RESET_ACCOUNT_DAILY_LIMIT=2,
)
def test_password_reset_per_account_daily_cap_suppresses_excess_requests():
    cache.clear()
    org, ws = _make_org_and_ws()
    user = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )
    client = APIClient()

    with (
        patch("accounts.services.password_reset.email_helper") as mock_email,
        patch("accounts.views.signup.track_mixpanel_event"),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
    ):
        responses = [
            client.post(
                PASSWORD_RESET_INITIATE_URL,
                {"email": user.email},
                format="json",
            )
            for _ in range(4)
        ]

    assert all(r.status_code == 200 for r in responses)
    assert mock_email.call_count == 2
    # Only the most recent issued reset token stays active.
    assert (
        AuthToken.objects.filter(
            user=user, auth_origin=PASSWORD_RESET_ORIGIN, is_active=True
        ).count()
        == 1
    )


@override_settings(
    PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS=0,
    PASSWORD_RESET_ACCOUNT_DAILY_LIMIT=5,
)
def test_password_reset_revokes_previous_active_reset_tokens():
    cache.clear()
    org, ws = _make_org_and_ws()
    user = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )
    client = APIClient()

    with (
        patch("accounts.services.password_reset.email_helper"),
        patch("accounts.views.signup.track_mixpanel_event"),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
    ):
        client.post(PASSWORD_RESET_INITIATE_URL, {"email": user.email}, format="json")
        first_token = AuthToken.objects.get(
            user=user, auth_origin=PASSWORD_RESET_ORIGIN, is_active=True
        )
        client.post(PASSWORD_RESET_INITIATE_URL, {"email": user.email}, format="json")

    first_token.refresh_from_db()
    assert not first_token.is_active
    assert (
        AuthToken.objects.filter(
            user=user, auth_origin=PASSWORD_RESET_ORIGIN, is_active=True
        ).count()
        == 1
    )


def test_password_reset_rate_limit_fails_closed_on_cache_error():
    org, ws = _make_org_and_ws()
    user = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )
    client = APIClient()

    with (
        patch(
            "accounts.views.signup.cache.add", side_effect=RuntimeError("redis down")
        ),
        patch("accounts.services.password_reset.email_helper") as mock_email,
        patch("accounts.views.signup.track_mixpanel_event"),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
    ):
        resp = client.post(
            PASSWORD_RESET_INITIATE_URL,
            {"email": user.email},
            format="json",
        )

    assert resp.status_code == 200
    assert mock_email.call_count == 0
    assert not AuthToken.objects.filter(
        user=user, auth_origin=PASSWORD_RESET_ORIGIN
    ).exists()
