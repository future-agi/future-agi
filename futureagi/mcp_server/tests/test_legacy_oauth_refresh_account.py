"""A legacy MCP OAuth refresh mints a token only when /mcp would accept it.

When the grant's user is deactivated, is no longer a member of the grant's
organization, or the workspace the grant is bound to is deactivated, the
refresh answers 400 invalid_grant and leaves the stored tokens unchanged.
Once the account is usable again, the same refresh token works.
"""

import pytest

from accounts.models.organization_membership import OrganizationMembership
from mcp_server.mcp_app import _authenticate_via_oauth
from mcp_server.models.connection import MCPConnection
from mcp_server.tests import test_legacy_oauth_refresh as legacy
from tfc.middleware.workspace_context import clear_workspace_context

client_credentials = legacy.client_credentials
pytestmark = [pytest.mark.django_db(transaction=True)]


def _set_user_active(user, workspace, active):
    user.is_active = active
    user.save(update_fields=["is_active"])


def _set_membership_active(user, workspace, active):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=workspace.organization
    ).update(is_active=active)


def _set_workspace_active(user, workspace, active):
    workspace.is_active = active
    workspace.save(update_fields=["is_active"])


CHANGES = {
    "user_deactivated": _set_user_active,
    "membership_removed": _set_membership_active,
    "workspace_deactivated": _set_workspace_active,
}


def _stored_tokens(user):
    connection = MCPConnection.no_workspace_objects.get(user=user, deleted=False)
    return (
        connection.oauth_token_encrypted,
        connection.oauth_token_expires_at,
        connection.oauth_refresh_token_encrypted,
    )


def _accepted_at_mcp(access_token):
    try:
        return _authenticate_via_oauth(access_token) is not None
    finally:
        clear_workspace_context()


def test_an_active_grant_refreshes_to_a_token_mcp_accepts(
    signed_in_client, client_credentials
):
    issued = legacy._approve_and_exchange(
        signed_in_client, client_credentials, ["context"]
    )

    renewed = legacy._refresh(client_credentials, issued["refresh_token"])

    assert renewed.status_code == 200, renewed.data
    assert _accepted_at_mcp(renewed.data["access_token"])


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_a_refresh_mcp_would_refuse_is_refused_and_works_again_once_restored(
    signed_in_client, client_credentials, user, workspace, change
):
    issued = legacy._approve_and_exchange(
        signed_in_client, client_credentials, ["context"]
    )
    connection = MCPConnection.no_workspace_objects.get(user=user, deleted=False)
    assert connection.workspace_id == workspace.id
    before = _stored_tokens(user)

    CHANGES[change](user, workspace, False)
    refused = legacy._refresh(client_credentials, issued["refresh_token"])

    assert refused.status_code == 400, refused.data
    assert refused.data["error"] == "invalid_grant"
    assert _stored_tokens(user) == before

    CHANGES[change](user, workspace, True)
    renewed = legacy._refresh(client_credentials, issued["refresh_token"])

    assert renewed.status_code == 200, renewed.data
    assert _accepted_at_mcp(renewed.data["access_token"])
