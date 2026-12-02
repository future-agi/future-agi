"""Signing in as a browser session does, for tests of endpoints that need it."""

import pytest
from rest_framework.test import APIClient

from tfc.middleware.workspace_context import clear_workspace_context

# The password the ``user`` fixture in conftest.py is created with.
TEST_USER_PASSWORD = "testpassword123"


class SignedInClient(APIClient):
    """Clears the workspace context around each request, as the request
    middleware does, so test code after a call sees no tenant scope."""

    def request(self, **kwargs):
        clear_workspace_context()
        try:
            return super().request(**kwargs)
        finally:
            clear_workspace_context()


def sign_in(user, *, organization=None, workspace=None, password=TEST_USER_PASSWORD):
    """An APIClient holding a token from POST /accounts/token/.

    Every request then runs the real authentication class, as a browser
    session does. ``force_authenticate`` skips that class, so endpoints that
    need the person's own sign-in refuse it. Sign in before turning on a
    second factor: with one on file the password step answers with a
    challenge instead of a token.
    """
    if organization is None and workspace is not None:
        organization = workspace.organization
    client = SignedInClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": password},
        format="json",
    )
    assert login.status_code == 200, login.content
    assert "access" in login.json(), login.json()
    headers = {"HTTP_AUTHORIZATION": f"Bearer {login.json()['access']}"}
    if organization is not None:
        headers["HTTP_X_ORGANIZATION_ID"] = str(organization.id)
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


@pytest.fixture
def signed_in_client(user, workspace):
    """The fixture user's own signed-in session, with auth_client's headers."""
    return sign_in(user, workspace=workspace)
