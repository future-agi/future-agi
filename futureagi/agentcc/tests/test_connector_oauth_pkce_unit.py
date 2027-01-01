"""Non-DB OAuth contract tests for the flagship connector PKCE paths."""

from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services import connector_oauth_discovery, mcp_connect_clients
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.connector_quick_connect import _declared_oauth2_discovery
from agentcc.services.credential_manager import encrypt_token
from agentcc.tests.mcp_upstream_oauth_helpers import CALLBACK, _response


@pytest.mark.parametrize(
    ("app_id", "pkce"), [("linkedin", False), ("youtube", True), ("spotify", True)]
)
def test_declared_flagship_oauth_preserves_provider_pkce(app_id, pkce):
    provider = {
        "id": "futureagi-rest",
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "authorizeUrl": "https://auth.example/authorize",
                "tokenUrl": "https://auth.example/token",
                "pkce": pkce,
                "scopes": ["openid"],
            },
        },
    }
    found = _declared_oauth2_discovery(provider, {})
    assert found is not None
    assert found[0].pkce is pkce


def test_oauth_discovery_defaults_to_pkce():
    found = connector_oauth_discovery.Discovery(
        issuer="https://auth.example",
        authorization_endpoint="https://auth.example/authorize",
        token_endpoint="https://auth.example/token",
    )
    assert found.pkce is True


def test_pkce_disabled_exchange_omits_code_verifier():
    captured = {}
    row = AgentccMCPConnectState(
        organization=Organization(),
        user=User(),
        server_id="linkedin",
        encrypted_verifier=encrypt_token(connect.NO_PKCE_VERIFIER),
        issuer="https://www.linkedin.com",
        token_endpoint="https://www.linkedin.com/oauth/v2/accessToken",
        client_id="linkedin-client",
        client_kind=mcp_connect_clients.DCR,
        client_auth=mcp_connect_clients.NONE,
        resource="",
        redirect_uri=CALLBACK,
        origin="https://www.linkedin.com",
    )

    def post(url, form, client, ref, *, max_bytes):
        captured.update(form)
        return _response(200, {"access_token": "access", "token_type": "Bearer"})

    with patch.object(connect.connect_clients, "post", post):
        tokens, reason = connect._exchange_code(
            row, "authorization-code", row.organization
        )

    assert reason == ""
    assert tokens is not None
    assert "code_verifier" not in captured
