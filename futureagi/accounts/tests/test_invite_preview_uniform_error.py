"""Regression tests for uniform invitation preview/accept error responses."""

import uuid

import pytest
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
def test_invitation_preview_gives_same_error_for_unknown_account_and_bad_link(method):
    org = Organization.objects.create(name="Invite Parity Org")
    existing_user = User.objects.create_user(
        email=f"invite-parity-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
        is_active=True,
    )

    unknown_uid = urlsafe_base64_encode(force_bytes(str(uuid.uuid4())))
    existing_uid = urlsafe_base64_encode(force_bytes(str(existing_user.pk)))
    bad_token = "invalid-token-value"

    client = APIClient()
    call = client.get if method == "get" else client.post
    kwargs = {"format": "json"} if method == "post" else {}
    # The POST body must pass AcceptInvitationRequestSerializer (which rejects
    # unknown fields), so the view itself answers and the account lookup runs.
    payload = (
        {"new_password": "NewPassword123!", "repeat_password": "NewPassword123!"}
        if method == "post"
        else None
    )

    def _hit(uid_part: str):
        url = f"/accounts/accept-invitation/{uid_part}/{bad_token}/"
        return call(url, payload, **kwargs) if method == "post" else call(url)

    resp_unknown = _hit(unknown_uid)
    resp_bad_token = _hit(existing_uid)
    resp_malformed = _hit("not-valid-base64!!!")

    assert resp_unknown.status_code == status.HTTP_400_BAD_REQUEST
    assert resp_bad_token.status_code == status.HTTP_400_BAD_REQUEST
    assert resp_malformed.status_code == status.HTTP_400_BAD_REQUEST
    assert resp_unknown.json() == resp_bad_token.json() == resp_malformed.json()
    assert "Invitation link is invalid or has expired." in str(resp_unknown.json())
