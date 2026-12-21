"""Inviting people while creating a workspace matches addresses by lower case."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import User

WORKSPACES_URL = "/accounts/workspaces/"
WORKSPACE_MEMBER = "workspace_member"


def _create(auth_client, name, emails):
    with patch("accounts.views.workspace.email_helper"):
        return auth_client.post(
            WORKSPACES_URL,
            {"name": name, "emails": emails, "role": WORKSPACE_MEMBER},
            format="json",
        )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestWorkspaceInviteEmailCase:
    def test_mixed_case_invite_is_stored_lower_case(self, auth_client):
        response = _create(auth_client, "Case Space One", ["New.Invitee@Example.Test"])

        assert response.status_code == status.HTTP_201_CREATED
        rows = User.objects.filter(email__iexact="new.invitee@example.test")
        assert [row.email for row in rows] == ["new.invitee@example.test"]
        assert response.json()["result"]["created_users"] == [
            "new.invitee@example.test"
        ]

    def test_existing_user_is_found_case_insensitively(self, auth_client, user):
        response = _create(auth_client, "Case Space Two", [user.email.upper()])

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["result"]["created_users"] == []
        assert User.objects.filter(email__iexact=user.email).count() == 1

    def test_two_accounts_differing_only_by_case_are_not_added(self, auth_client, user):
        """Neither twin is picked: the address is reported as not added."""
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        twins = []
        for address in ("dup.case@example.test", "Dup.Case@example.test"):
            twin = User.objects.create_user(
                email=address,
                password="synthetic-password",
                name="Synthetic Twin",
                organization=user.organization,
                organization_role=OrganizationRoles.MEMBER,
            )
            OrganizationMembership.no_workspace_objects.create(
                user=twin,
                organization=user.organization,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            )
            twins.append(twin)

        response = _create(auth_client, "Case Space Three", ["DUP.CASE@example.test"])

        from tfc.utils.error_codes import get_error_message

        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        refused = {
            "email": "dup.case@example.test",
            "error": get_error_message("CANNOT_INVITE_ADDRESS"),
        }
        assert result["failed_users"] == [refused]
        assert result["added_users"] == []
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user__in=twins
        ).exists()

    def test_pending_invite_in_another_case_is_not_rebound_or_mailed(
        self, auth_client, user
    ):
        from accounts.models.organization_invite import (
            InviteStatus,
            OrganizationInvite,
        )
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles
        from tfc.utils.error_codes import get_error_message

        pending = User.objects.create(
            email="Pending.Case@example.test",
            name="Pending Case",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=False,
        )
        pending.set_unusable_password()
        pending.save()
        OrganizationMembership.no_workspace_objects.create(
            user=pending,
            organization=user.organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        OrganizationInvite.objects.create(
            organization=user.organization,
            target_email="Pending.Case@example.test",
            org_role=OrganizationRoles.MEMBER,
            status=InviteStatus.PENDING,
            invited_by=user,
            accepted_by=pending,
        )

        with patch("accounts.views.workspace.email_helper") as mock_mail:
            response = auth_client.post(
                WORKSPACES_URL,
                {
                    "name": "Case Space Pending",
                    "emails": ["pending.case@example.test"],
                    "role": WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        assert result["added_users"] == []
        assert result["created_users"] == []
        assert result["failed_users"] == [
            {
                "email": "pending.case@example.test",
                "error": get_error_message("CANNOT_INVITE_ADDRESS"),
            }
        ]
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user=pending
        ).exists()
        mock_mail.assert_not_called()

    def test_exact_address_wins_over_case_variant_sibling(self, auth_client, user):
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        exact_user = User.objects.create_user(
            email="exact.twin@example.test",
            password="synthetic-password",
            name="Exact Twin",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        sibling_user = User.objects.create_user(
            email="Exact.Twin@example.test",
            password="synthetic-password",
            name="Sibling Twin",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        for member in (exact_user, sibling_user):
            OrganizationMembership.no_workspace_objects.create(
                user=member,
                organization=user.organization,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            )

        response = _create(
            auth_client, "Case Space Exact", ["exact.twin@example.test"]
        )

        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        assert result["added_users"] == ["exact.twin@example.test"]
        assert result["failed_users"] == []
        assert WorkspaceMembership.no_workspace_objects.filter(
            user=exact_user
        ).exists()
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user=sibling_user
        ).exists()
