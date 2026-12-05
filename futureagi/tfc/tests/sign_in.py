"""A test client carrying a user's own sign-in.

``force_authenticate`` lets a user in with no token, the way a connected app's
call reaches the API, so endpoints that need the user's own sign-in refuse it.
``sign_in`` instead hands the client an access token of the kind the sign-in
endpoint issues, sent as a bearer header as the web app sends it.
"""

from __future__ import annotations

from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType


def sign_in(user, *, organization=None, workspace=None) -> APIClient:
    """An ``APIClient`` signed in as ``user``, choosing ``organization`` and
    ``workspace`` when given (the organization defaults to the workspace's)."""
    row = AuthToken.no_workspace_objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        last_used_at=timezone.now(),
        is_active=True,
    )
    token = generate_encrypted_message({"user_id": str(user.id), "id": str(row.id)})
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    if organization is None and workspace is not None:
        organization = workspace.organization
    if organization is not None:
        headers["HTTP_X_ORGANIZATION_ID"] = str(organization.id)
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client = APIClient()
    client.credentials(**headers)
    return client
