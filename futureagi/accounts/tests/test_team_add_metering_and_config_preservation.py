"""Regression tests for team-add usage metering and preserving User.config across account saves."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.management.commands.changepassword import (
    Command as ChangepasswordCommand,
)
from django.core.management import call_command
from django.test import RequestFactory
from rest_framework.test import APIClient

from accounts.admin import CustomUserAdmin
from accounts.models import Organization, User
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.mark.django_db
def test_team_add_meters_only_eligible_new_members_not_existing_or_invalid():
    org = Organization.objects.create(name="Meter Org")
    other_org = Organization.objects.create(name="Other Meter Org")
    ws = Workspace.objects.create(name="Default WS", organization=org, is_default=True)

    owner_user = User.objects.create_user(
        email="owner-meter@example.com",
        password="Password123!",
        name="Owner User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner_user, organization=org, role=OrganizationRoles.OWNER, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner_user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )

    existing_member = User.objects.create_user(
        email="already-in-org@example.com",
        password="Password123!",
        name="Existing",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=existing_member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    User.objects.create_user(
        email="in-other-org@example.com",
        password="Password123!",
        name="Other Org User",
        organization=other_org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    client = APIClient()
    client.force_authenticate(user=owner_user)

    mock_meter = MagicMock(return_value=SimpleNamespace(status="SUCCESS", config="{}"))
    with (
        patch(
            "accounts.views.workspace_management.log_and_deduct_cost_for_resource_request",
            mock_meter,
        ),
        patch("accounts.views.workspace_management.email_helper"),
        patch("accounts.views.workspace_management.track_mixpanel_event"),
    ):
        resp = client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": "already-in-org@example.com",
                        "name": "Existing",
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    {
                        "email": "in-other-org@example.com",
                        "name": "Other",
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    {
                        "email": "brand-new@example.com",
                        "name": "Brand New",
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    {
                        "email": "BRAND-NEW@example.com",
                        "name": "Duplicate In Batch",
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                ],
            },
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )

    assert resp.status_code == 400
    assert mock_meter.call_count == 1
    assert mock_meter.call_args.kwargs["config"]["extra_users"] == 1
    assert User.objects.filter(email="brand-new@example.com", organization=org).exists()


@pytest.mark.django_db
def test_team_add_skips_metering_when_all_addresses_are_rejected():
    org = Organization.objects.create(name="Zero Meter Org")
    ws = Workspace.objects.create(name="Default WS", organization=org, is_default=True)

    owner_user = User.objects.create_user(
        email="owner-zero-meter@example.com",
        password="Password123!",
        name="Owner User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner_user, organization=org, role=OrganizationRoles.OWNER, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner_user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )
    User.objects.create_user(
        email="dup-only@example.com",
        password="Password123!",
        name="Dup",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    client = APIClient()
    client.force_authenticate(user=owner_user)

    mock_meter = MagicMock(
        return_value=SimpleNamespace(status="RESOURCE_LIMIT", config="{}")
    )
    with (
        patch(
            "accounts.views.workspace_management.log_and_deduct_cost_for_resource_request",
            mock_meter,
        ),
        patch("accounts.views.workspace_management.track_mixpanel_event"),
    ):
        resp = client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": "dup-only@example.com",
                        "name": "Dup",
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    }
                ],
            },
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )

    assert resp.status_code == 400
    assert mock_meter.call_count == 0


@pytest.mark.django_db
def test_resend_invite_preserves_concurrent_user_config_writes():
    org = Organization.objects.create(name="Resend Config Org")
    ws = Workspace.objects.create(name="Default WS", organization=org, is_default=True)

    admin_user = User.objects.create_user(
        email="admin-resend-cfg@example.com",
        password="Password123!",
        name="Admin",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=admin_user, organization=org, role=OrganizationRoles.ADMIN, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=admin_user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )

    invitee = User.objects.create_user(
        email="invitee-resend-cfg@example.com",
        password="Password123!",
        name="Invitee",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        invited_by=admin_user,
        is_active=False,
        config={"initial": True},
    )
    old_password_hash = invitee.password
    OrganizationInvite.objects.create(
        organization=org,
        target_email=invitee.email,
        level=Level.MEMBER,
        invited_by=admin_user,
        status=InviteStatus.PENDING,
    )

    real_refresh = __import__(
        "accounts.views.workspace_management",
        fromlist=["refresh_pending_invite_expiration"],
    ).refresh_pending_invite_expiration

    def refresh_with_concurrent_config_write(*args, **kwargs):
        result = real_refresh(*args, **kwargs)
        User.objects.filter(pk=invitee.pk).update(
            config={"initial": True, "saved_marker": "concurrent_write"}
        )
        return result

    client = APIClient()
    client.force_authenticate(user=admin_user)
    with (
        patch(
            "accounts.views.workspace_management.refresh_pending_invite_expiration",
            side_effect=refresh_with_concurrent_config_write,
        ),
        patch("accounts.views.workspace_management.email_helper"),
    ):
        resp = client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(invitee.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )

    assert resp.status_code == 200
    invitee.refresh_from_db()
    assert invitee.password != old_password_hash
    assert invitee.config.get("saved_marker") == "concurrent_write"


@pytest.mark.django_db
def test_admin_save_model_and_password_form_preserve_concurrent_user_config():
    org = Organization.objects.create(name="Admin Config Org")
    staff_user = User.objects.create_user(
        email="staff-admin-cfg@example.com",
        password="Password123!",
        name="Staff",
        organization=org,
        is_staff=True,
        is_superuser=True,
        is_active=True,
    )
    target = User.objects.create_user(
        email="target-admin-cfg@example.com",
        password="Password123!",
        name="Target Before",
        organization=org,
        is_active=True,
        config={"initial": True},
    )

    user_admin = CustomUserAdmin(User, AdminSite())
    req = RequestFactory().post("/admin/accounts/user/")
    req.user = staff_user

    stale_obj = User.objects.get(pk=target.pk)
    stale_obj.name = "Target After"
    User.objects.filter(pk=target.pk).update(
        config={"initial": True, "saved_marker": "concurrent_write"}
    )

    fake_form = SimpleNamespace(changed_data=["name"])
    user_admin.save_model(req, stale_obj, fake_form, change=True)

    target.refresh_from_db()
    assert target.name == "Target After"
    assert target.config.get("saved_marker") == "concurrent_write"

    stale_pw_user = User.objects.get(pk=target.pk)
    User.objects.filter(pk=target.pk).update(
        config={"initial": True, "saved_marker": "concurrent_write", "extra_flag": 1}
    )
    pw_form = user_admin.change_password_form(
        stale_pw_user,
        {"password1": "NewStrongPass987!", "password2": "NewStrongPass987!"},
    )
    assert pw_form.is_valid(), pw_form.errors
    pw_form.save()

    target.refresh_from_db()
    assert target.check_password("NewStrongPass987!")
    assert target.config.get("saved_marker") == "concurrent_write"
    assert target.config.get("extra_flag") == 1


@pytest.mark.django_db
def test_changepassword_command_preserves_concurrent_user_config():
    org = Organization.objects.create(name="ChangePw Config Org")
    target = User.objects.create_user(
        email="changepw-cfg@example.com",
        password="Password123!",
        name="ChangePw Target",
        organization=org,
        is_active=True,
        config={"initial": True},
    )

    prompt_count = {"n": 0}

    def fake_get_pass(self, prompt="Password: "):
        prompt_count["n"] += 1
        if prompt_count["n"] == 1:
            User.objects.filter(pk=target.pk).update(
                config={"initial": True, "saved_marker": "concurrent_write"}
            )
        return "RecoveredStrong987!"

    with patch.object(ChangepasswordCommand, "_get_pass", fake_get_pass):
        call_command("changepassword", target.email)

    target.refresh_from_db()
    assert target.check_password("RecoveredStrong987!")
    assert target.config.get("saved_marker") == "concurrent_write"
