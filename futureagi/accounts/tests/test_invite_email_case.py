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
