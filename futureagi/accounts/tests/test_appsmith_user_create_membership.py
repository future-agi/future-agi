"""The Appsmith admin user create makes the Owner of a new organization.

Without an OrganizationMembership row that Owner resolved to no workspace
level, so every dataset run or edit answered 403.
"""

import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.views.appsmith import UserApiView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.mark.django_db
def test_created_owner_belongs_to_the_new_organization():
    email = f"appsmith-{uuid.uuid4().hex[:8]}@futureagi.com"
    request = APIRequestFactory().post(
        "/accounts/appsmith/users/",
        {
            "email": email,
            "password": "a-long-password-123",
            "organization_name": "Appsmith Org",
            "send_credential": False,
        },
        format="json",
    )
    with patch(
        "tfc.permissions.permissions.APIKeyPermission.has_permission",
        return_value=True,
    ):
        response = UserApiView.as_view()(request)

    assert response.status_code == 201
    user = User.objects.get(email=email)
    rows = list(
        OrganizationMembership._base_manager.filter(
            user=user, organization=user.organization
        )
    )
    assert len(rows) == 1
    assert rows[0].is_active and not rows[0].deleted
    assert rows[0].role == OrganizationRoles.OWNER.value
    assert rows[0].level == Level.OWNER
