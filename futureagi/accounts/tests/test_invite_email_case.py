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
