"""The MCP OAuth token endpoint stops issuing tokens to an account that is no
longer active.

An authorization code or refresh token stays well formed after its user is
deactivated or leaves the organization; the exchange then answers
``invalid_grant``, byte for byte the same answer as an unknown grant, and
stores nothing. The refusal is counted toward the invalid-attempt lockout like
any invalid grant, and only an exchange that passes the account check clears
the count.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_utils import generate_refresh_token, hash_client_secret
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = pytest.mark.django_db

TOKEN_URL = "/mcp/oauth/token/"
CLIENT_ID = "synthetic-mcp-client"
CLIENT_SECRET = "synthetic-client-secret"
REDIRECT_URI = "https://client.example.com/callback"
STORED_ACCESS = "synthetic-stored-access"
INACTIVE = {"error": "invalid_grant"}
# Header names whose presence can depend on the moment, not on the answer.
VOLATILE_HEADERS = {"date", "vary"}


@pytest.fixture(autouse=True)
def _fresh_token_limits(settings):
    # The client throttle is keyed on client_id across addresses, so every
    # test starts from an empty cache with room for its few requests.
    settings.MCP_OAUTH_TOKEN_IP_THROTTLE_RATE = "100/min"
    settings.MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE = "100/min"
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def oauth_client(user, workspace):
    set_workspace_context(
        workspace=workspace, organization=user.organization, user=user
    )
    return MCPOAuthClient.objects.create(
        client_id=CLIENT_ID,
        client_secret_hash=hash_client_secret(CLIENT_SECRET),
        name="Synthetic MCP client",
        redirect_uris=[REDIRECT_URI],
    )


def _deactivate_user(user):
    User.objects.filter(pk=user.pk).update(is_active=False)


def _reactivate_user(user):
    User.objects.filter(pk=user.pk).update(is_active=True)


def _set_membership_active(user, active):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=user.organization
    ).update(is_active=active)


def _deactivate_membership(user):
    _set_membership_active(user, False)


def _reactivate_membership(user):
    _set_membership_active(user, True)


CHANGES = pytest.mark.parametrize(
    "change, undo",
    [
        (_deactivate_user, _reactivate_user),
        (_deactivate_membership, _reactivate_membership),
    ],
    ids=["user", "membership"],
)


def _auth_code(user, workspace, client, code_value):
    return MCPOAuthCode.objects.create(
        code=code_value,
        client=client,
        user=user,
        organization=user.organization,
        workspace=workspace,
        redirect_uri=REDIRECT_URI,
        scope=["evaluations"],
    )


def _connection(user, workspace):
    refresh_token = generate_refresh_token(
        user_id=user.id, org_id=user.organization_id, client_id=CLIENT_ID
    )
    connection = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        oauth_token_encrypted=STORED_ACCESS,
        oauth_refresh_token_encrypted=refresh_token,
    )
    return connection, refresh_token


def _post(payload, remote_addr="198.51.100.31"):
    return APIClient().post(
        TOKEN_URL,
        {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, **payload},
        format="json",
        REMOTE_ADDR=remote_addr,
    )


def _exchange_code(code_value):
    return _post(
        {
            "grant_type": "authorization_code",
            "code": code_value,
            "redirect_uri": REDIRECT_URI,
        }
    )


def _refresh(refresh_token):
    return _post({"grant_type": "refresh_token", "refresh_token": refresh_token})


def _stored_access_tokens(user):
    return [
        connection.oauth_token_encrypted
        for connection in MCPConnection.no_workspace_objects.filter(
            user=user, deleted=False
        )
        if connection.oauth_token_encrypted
    ]


@CHANGES
def test_code_exchange_for_an_inactive_account_is_refused_and_stores_nothing(
    user, workspace, oauth_client, change, undo
):
    code = _auth_code(user, workspace, oauth_client, "synthetic-code-1")
    change(user)

    refused = _exchange_code("synthetic-code-1")

    assert refused.status_code == 400
    assert refused.data == INACTIVE
    assert _stored_access_tokens(user) == []
    # The code was claimed before the check, so it cannot be replayed later.
    code.refresh_from_db()
    assert code.used is True

    # Once the account is active again, a fresh code is exchanged as usual.
    undo(user)
    _auth_code(user, workspace, oauth_client, "synthetic-code-2")
    issued = _exchange_code("synthetic-code-2")

    assert issued.status_code == 200, issued.data
    assert issued.data["access_token"]
    assert issued.data["refresh_token"]
    assert _stored_access_tokens(user) == [issued.data["access_token"]]


@CHANGES
def test_refresh_for_an_inactive_account_is_refused_and_keeps_the_stored_token(
    user, workspace, oauth_client, change, undo
):
    connection, refresh_token = _connection(user, workspace)

    first = _refresh(refresh_token)
    assert first.status_code == 200, first.data
    connection.refresh_from_db()
    assert connection.oauth_token_encrypted == first.data["access_token"]
    stored = connection.oauth_token_encrypted
    stored_expiry = connection.oauth_token_expires_at

    change(user)
    refused = _refresh(refresh_token)

    assert refused.status_code == 400
    assert refused.data == INACTIVE
    connection.refresh_from_db()
    assert connection.oauth_token_encrypted == stored
    assert connection.oauth_token_expires_at == stored_expiry
    assert connection.oauth_refresh_token_encrypted == refresh_token

    # The same refresh token works again once the account is active.
    undo(user)
    again = _refresh(refresh_token)
    assert again.status_code == 200, again.data
    connection.refresh_from_db()
    assert connection.oauth_token_encrypted == again.data["access_token"]


def test_refresh_for_an_active_account_replaces_the_stored_token(
    user, workspace, oauth_client
):
    connection, refresh_token = _connection(user, workspace)

    response = _refresh(refresh_token)

    assert response.status_code == 200, response.data
    assert response.data["token_type"] == "Bearer"
    connection.refresh_from_db()
    assert connection.oauth_token_encrypted == response.data["access_token"]
    assert connection.oauth_token_encrypted != STORED_ACCESS


def _header_names(response):
    return {name.lower() for name in response.headers} - VOLATILE_HEADERS


def _assert_same_answer(refused, other):
    assert refused.status_code == other.status_code
    assert refused.content == other.content
    assert refused["Content-Type"] == other["Content-Type"]
    assert _header_names(refused) == _header_names(other)


@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
def test_an_inactive_account_refusal_is_counted_like_an_invalid_grant(
    user, workspace, oauth_client, grant
):
    _auth_code(user, workspace, oauth_client, "synthetic-code-3")
    _, refresh_token = _connection(user, workspace)
    _deactivate_user(user)

    with (
        patch(
            "mcp_server.views.oauth.record_invalid_token_attempt", return_value=0
        ) as record,
        patch("mcp_server.views.oauth.clear_invalid_token_attempts") as clear,
    ):
        if grant == "authorization_code":
            refused = _exchange_code("synthetic-code-3")
        else:
            refused = _refresh(refresh_token)

        assert refused.status_code == 400
        assert refused.data == INACTIVE
        record.assert_called_once()
        clear.assert_not_called()

        # A grant that is not valid is counted through the same patched name.
        unknown = _refresh("synthetic-unknown-refresh-token")
        assert unknown.status_code == 400
        assert unknown.data["error"] == "invalid_grant"
        assert record.call_count == 2
        clear.assert_not_called()

        # Once the account is active again, a valid grant clears the count.
        _reactivate_user(user)
        issued = _refresh(refresh_token)
        assert issued.status_code == 200, issued.data
        clear.assert_called_once()
        assert record.call_count == 2

    # The caller cannot tell an inactive account from an unknown grant.
    unknown_code = _exchange_code("synthetic-unknown-code")
    assert unknown_code.status_code == 400
    _assert_same_answer(refused, unknown)
    _assert_same_answer(refused, unknown_code)
