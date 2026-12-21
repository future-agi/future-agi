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
from tfc.middleware.workspace_context import clear_workspace_context


class SignedInClient(APIClient):
    """An ``APIClient`` that leaves no request context behind.

    A request authenticated by token sets the organization and workspace for
    the thread, as in production. The test thread outlives the request, so the
    context is cleared afterwards; otherwise the next request or query in the
    test would run in this request's organization.
    """

    def request(self, **kwargs):
        try:
            return super().request(**kwargs)
        finally:
            clear_workspace_context()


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
    client = SignedInClient()
    client.credentials(**headers)
    return client


def password_sign_in(user, workspace) -> SignedInClient:
    """A client signed in through the sign-in endpoint with ``user``'s test
    password, choosing ``workspace`` and its organization.

    Request the fixture that uses this before any fixture that turns on a
    second factor: with one on file, a password login answers with a challenge.
    """
    client = SignedInClient()
    response = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert response.status_code == 200, response.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {response.json()['access']}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client
