"""The MCP OAuth approve and consent endpoints answer a signed-in user only.

An organization API key, a connected app's MCP OAuth access token, or a call
forced in for the user with no sign-in (the way the MCP executor calls the
API), is refused before the view runs, so it
cannot approve a connected app on its user's behalf; the same request from the
user's own sign-in still reaches the view.
"""

from types import SimpleNamespace

import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_provider import APPROVE_PREFIX, APPROVE_TTL, CODE_PREFIX
from mcp_server.oauth_utils import generate_oauth_token, hash_client_secret
from mcp_server.views import oauth_approve

pytestmark = pytest.mark.django_db

APPROVE_URL = "/mcp/oauth/approve/"
CONSENT_URL = "/mcp/oauth/consent/"
REDIRECT_URI = "https://client.example.com/callback"
CLIENT_ID = "synthetic-client"
FIXED_CODE = "synthetic-approved-code"
REFUSED_CODE = "api_key_not_allowed"


def _key_client(user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="person-key",
        organization=user.organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _forced_client(user, workspace):
    """Authenticated as ``user`` with no token, as the MCP executor calls in."""
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _connected_app_client(user, workspace):
    """Sends an MCP OAuth access token, as a connected app holds one."""
    token, _ = generate_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=workspace.id,
        client_id=CLIENT_ID,
        scope=["evaluations"],
    )
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token}",
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _signed_in_client(user, workspace):
    """Log in through /accounts/token/ so the real authentication class runs."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _pending_approval(request_id="synthetic-request"):
    # The shape the OAuth provider stores when it redirects to the consent page.
    cache.set(
        f"{APPROVE_PREFIX}{request_id}",
        {
            "client_id": CLIENT_ID,
            "client_name": "Synthetic MCP client",
            "scopes": ["evaluations"],
            "code_challenge": "synthetic-challenge",
            "redirect_uri": REDIRECT_URI,
            "redirect_uri_provided_explicitly": True,
            "resource": None,
            "state": "synthetic-state",
        },
        APPROVE_TTL,
    )
    return request_id


def test_approve_refuses_an_api_key_and_answers_a_signed_in_user(
    user, workspace, monkeypatch
):
    monkeypatch.setattr(
        oauth_approve,
        "secrets",
        SimpleNamespace(token_urlsafe=lambda nbytes: FIXED_CODE),
    )
    request_id = _pending_approval()
    body = {"request_id": request_id, "approved": True}

    refused = _key_client(user, workspace).post(APPROVE_URL, body, format="json")

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    assert refused.json()["code"] == REFUSED_CODE
    assert cache.get(f"{CODE_PREFIX}{FIXED_CODE}") is None
    # The pending request was not consumed.
    assert cache.get(f"{APPROVE_PREFIX}{request_id}") is not None

    forced = _forced_client(user, workspace).post(APPROVE_URL, body, format="json")

    assert forced.status_code == status.HTTP_403_FORBIDDEN, forced.json()
    assert forced.json()["code"] == REFUSED_CODE
    assert cache.get(f"{CODE_PREFIX}{FIXED_CODE}") is None
    assert cache.get(f"{APPROVE_PREFIX}{request_id}") is not None

    signed_in = _signed_in_client(user, workspace)
    approved = signed_in.post(APPROVE_URL, body, format="json")

    assert approved.status_code == status.HTTP_200_OK, approved.json()
    assert f"code={FIXED_CODE}" in approved.json()["result"]["redirect_url"]
    assert cache.get(f"{CODE_PREFIX}{FIXED_CODE}")["user_id"] == str(user.id)
    assert cache.get(f"{APPROVE_PREFIX}{request_id}") is None


def test_consent_refuses_an_api_key_and_answers_a_signed_in_user(user, workspace):
    MCPOAuthClient.objects.create(
        client_id=CLIENT_ID,
        client_secret_hash=hash_client_secret("synthetic-secret"),
        name="Synthetic MCP client",
        redirect_uris=[REDIRECT_URI],
    )
    body = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "state": "synthetic-state",
        "approved": True,
        "selected_groups": ["evaluations"],
    }

    refused = _key_client(user, workspace).post(CONSENT_URL, body, format="json")

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    assert refused.json()["code"] == REFUSED_CODE
    assert not MCPOAuthCode.objects.exists()

    forced = _forced_client(user, workspace).post(CONSENT_URL, body, format="json")

    assert forced.status_code == status.HTTP_403_FORBIDDEN, forced.json()
    assert forced.json()["code"] == REFUSED_CODE
    assert not MCPOAuthCode.objects.exists()

    signed_in = _signed_in_client(user, workspace)
    approved = signed_in.post(CONSENT_URL, body, format="json")

    assert approved.status_code == status.HTTP_200_OK, approved.json()
    code = MCPOAuthCode.objects.get()
    assert code.user_id == user.id
    redirect_url = approved.json()["result"]["redirect_url"]
    assert redirect_url.startswith(f"{REDIRECT_URI}?code=")


def test_an_mcp_oauth_token_cannot_approve_or_consent(user, workspace, monkeypatch):
    """Regression pin: a connected app's token never approves or consents.

    The token is turned away by authentication (401) before the sign-in
    requirement runs, so this passes without that requirement too. It pins
    the outcome, not the new check; the tests above cover the check.
    """
    monkeypatch.setattr(
        oauth_approve,
        "secrets",
        SimpleNamespace(token_urlsafe=lambda nbytes: FIXED_CODE),
    )
    MCPOAuthClient.objects.create(
        client_id=CLIENT_ID,
        client_secret_hash=hash_client_secret("synthetic-secret"),
        name="Synthetic MCP client",
        redirect_uris=[REDIRECT_URI],
    )
    request_id = _pending_approval()
    client = _connected_app_client(user, workspace)

    approve = client.post(
        APPROVE_URL, {"request_id": request_id, "approved": True}, format="json"
    )
    consent = client.post(
        CONSENT_URL,
        {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "state": "synthetic-state",
            "approved": True,
            "selected_groups": ["evaluations"],
        },
        format="json",
    )

    refused = (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
    assert approve.status_code in refused, approve.content
    assert consent.status_code in refused, consent.content
    assert cache.get(f"{CODE_PREFIX}{FIXED_CODE}") is None
    assert cache.get(f"{APPROVE_PREFIX}{request_id}") is not None
    assert not MCPOAuthCode.objects.exists()
