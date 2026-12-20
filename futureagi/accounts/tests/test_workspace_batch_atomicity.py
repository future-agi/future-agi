"""
Workspace creation and workspace member additions must be atomic on refusal:
if any later entry in a batch is refused or fails the request, earlier entries
leave no saved account, membership, or workspace, and no invitation email is
sent. Valid batches persist and send invitation emails only after commit.
"""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invite_identity import InviteAddressRefused
from tfc.constants.roles import OrganizationRoles

WORKSPACES_URL = "/accounts/workspaces/"


@pytest.fixture
def other_org_user(db):
    other_org = Organization.objects.create(name="Separate Tenant Org")
    return User.objects.create_user(
        email="outsider@separate-tenant.example",
        password="synthetic-password-123",
        name="Outsider User",
        organization=other_org,
        is_active=True,
    )


@pytest.fixture
def member_user(db, organization):
    member = User.objects.create_user(
        email="existing.member@example.invalid",
        password="synthetic-password-123",
        name="Existing Member",
        organization=organization,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    return member


@pytest.fixture
def second_workspace(db, organization, user):
    ws = Workspace.objects.create(
        name="Second Batch Space",
        organization=organization,
        is_default=False,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )
    return ws


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestWorkspaceBatchAtomicity:
    def test_members_add_later_other_org_refusal_rolls_back_earlier_account_and_mail(
        self,
        auth_client,
        workspace,
        other_org_user,
        django_capture_on_commit_callbacks,
    ):
        fresh_email = "first.invitee@example.invalid"
        before_memberships = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace
        ).count()

        # An other-org address normally gets a real pending invite here; this
        # one is refused (InviteAddressRefused, e.g. a membership removed
        # below org Admin), which must still undo the earlier entry.
        with (
            patch("accounts.views.workspace.email_helper") as send_mail,
            patch(
                "accounts.views.rbac_views.invite_account_from_another_org",
                side_effect=InviteAddressRefused,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                f"{WORKSPACES_URL}{workspace.id}/members/",
                {
                    "users": [
                        {
                            "email": fresh_email,
                            "role": OrganizationRoles.WORKSPACE_MEMBER,
                        },
                        {
                            "email": other_org_user.email,
                            "role": OrganizationRoles.WORKSPACE_MEMBER,
                        },
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not User.objects.filter(email=fresh_email).exists()
        assert (
            WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).count()
            == before_memberships
        )
        send_mail.assert_not_called()

    def test_members_add_later_entry_error_rolls_back_earlier_account_and_mail(
        self,
        auth_client,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        fresh_email = "first.error.batch@example.invalid"
        before_memberships = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace
        ).count()

        with (
            patch("accounts.views.workspace.email_helper") as send_mail,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                f"{WORKSPACES_URL}{workspace.id}/members/",
                {
                    "users": [
                        {
                            "email": fresh_email,
                            "role": OrganizationRoles.WORKSPACE_MEMBER,
                        },
                        {
                            "email": "",
                            "role": OrganizationRoles.WORKSPACE_MEMBER,
                        },
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not User.objects.filter(email=fresh_email).exists()
        assert (
            WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).count()
            == before_memberships
        )
        send_mail.assert_not_called()

    def test_members_add_valid_batch_persists_and_sends_mail_on_commit(
        self,
        auth_client,
        second_workspace,
        member_user,
        django_capture_on_commit_callbacks,
    ):
        fresh_email = "valid.member.batch@example.invalid"

        with (
            patch("accounts.views.workspace.email_helper") as send_mail,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                f"{WORKSPACES_URL}{second_workspace.id}/members/",
                {
                    "users": [
                        {
                            "email": fresh_email,
                            "role": OrganizationRoles.WORKSPACE_MEMBER,
                        },
                        {
                            "email": member_user.email,
                            "role": OrganizationRoles.WORKSPACE_VIEWER,
                        },
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        new_user = User.objects.get(email=fresh_email)
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace=second_workspace, user=new_user, is_active=True
        ).exists()
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace=second_workspace, user=member_user, is_active=True
        ).exists()
        send_mail.assert_called_once()

    def test_workspace_create_failure_after_earlier_invite_rolls_back_and_sends_no_mail(
        self,
        auth_client,
        member_user,
        django_capture_on_commit_callbacks,
    ):
        fresh_email = "first.create.batch@example.invalid"
        ws_name = "Rollback On Failure Space"
        real_create = WorkspaceMembership.no_workspace_objects.create
        calls = 0

        def fail_on_existing_member_seat(*args, **kwargs):
            nonlocal calls
            calls += 1
            if kwargs.get("user") == member_user:
                raise RuntimeError("simulated seat persistence error")
            return real_create(*args, **kwargs)

        with (
            patch("accounts.views.workspace.email_helper") as send_mail,
            patch(
                "accounts.services.workspace_membership.WorkspaceMembership.no_workspace_objects.create",
                side_effect=fail_on_existing_member_seat,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                WORKSPACES_URL,
                {
                    "name": ws_name,
                    "emails": [fresh_email, member_user.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Workspace.objects.filter(name=ws_name).exists()
        assert not User.objects.filter(email=fresh_email).exists()
        send_mail.assert_not_called()

    def test_workspace_create_valid_batch_persists_and_sends_mail_on_commit(
        self,
        auth_client,
        member_user,
        django_capture_on_commit_callbacks,
    ):
        fresh_email = "valid.create.batch@example.invalid"
        ws_name = "Valid Commit Space"

        with (
            patch("accounts.views.workspace.email_helper") as send_mail,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                WORKSPACES_URL,
                {
                    "name": ws_name,
                    "emails": [fresh_email, member_user.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        created_ws = Workspace.objects.get(name=ws_name)
        new_user = User.objects.get(email=fresh_email)
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace=created_ws, user=new_user, is_active=True
        ).exists()
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace=created_ws, user=member_user, is_active=True
        ).exists()
        send_mail.assert_called_once()
