"""A profile update from an account erased mid-session answers not found.

An account in an organization is erased only with that organization named as
the erase scope, so the account is erased that way here before its old session
sends the request.
"""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from accounts.services.hard_erase import authorized_scope

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def test_full_name_update_from_an_erased_account_is_not_found(organization):
    account = User.objects.create_user(
        email="erased-profile@futureagi.com",
        password="erased-profile-password",
        name="Erased Account",
        organization=organization,
    )
    client = APIClient()
    client.force_authenticate(user=account)
    account_id = account.pk
    with authorized_scope([organization.pk], using="default"):
        account.delete()
    assert not User.objects.filter(pk=account_id).exists()

    response = client.post(
        "/accounts/update-user-full-name/",
        {"name": "Ghost User"},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    data = response.json()
    assert data["status"] is False
    assert data["type"] == "not_found"
    assert data["code"] == "not_found"
    assert data["detail"] == "User does not exist."
    assert data["message"] == data["detail"]
    assert data["error"] == data["detail"]
    assert data["result"] == data["detail"]
    assert str(account_id) not in str(data)
