"""MCP client OAuth sign-in (K2 apps, Claude Desktop) is on by default in code.

Self-hosted: unset means on. Hosted (US/EU/DEV) stays off until its own
turn-on. An explicit false turns it off and hides the routes. Every test owns
its flags: the shared conftest otherwise switches both on through settings.
"""

import json
from unittest.mock import MagicMock
from urllib.parse import urlencode

import jwt
import pytest
from django.core.cache import cache

from agentcc import mcp_features
from agentcc.tests import mcp_oauth_helpers as h

CLIENT = mcp_features.CLIENT_OAUTH
K2 = mcp_features.K2_APPS
DISCOVERY = "/.well-known/oauth-authorization-server/agentcc/mcp-oauth"
REGISTER = "/agentcc/mcp-oauth/register"
TOKEN = "/agentcc/mcp-oauth/token"
SELF_HOSTED = ("", "local", "self-hosted", "staging", "US-east")
HOSTED = ("US", "EU", "DEV", " us ", "eu", "\tdev\n")


def _unset(settings, monkeypatch, deployment=""):
    """The default: no env var, no setting, whatever the deployment says."""
    for name in (CLIENT, K2):
        monkeypatch.delenv(name, raising=False)
        if hasattr(settings, name):
            delattr(settings, name)
    settings.CLOUD_DEPLOYMENT = deployment


@pytest.fixture(autouse=True)
def _as_settings(settings, monkeypatch):
    h.configure(settings)
    from agentcc.services.gateway_admin import mcp_oauth as gateway_keys_module

    monkeypatch.setattr(gateway_keys_module, "push_keys", MagicMock())
    cache.clear()
    yield
    cache.clear()


@pytest.mark.parametrize("name", (CLIENT, K2))
@pytest.mark.parametrize("deployment", SELF_HOSTED)
def test_unset_selfhosted_enabled_despite_false_setting(
    settings, monkeypatch, name, deployment
):
    _unset(settings, monkeypatch, deployment)
    setattr(settings, name, False)
    assert mcp_features.enabled(name) is True


@pytest.mark.parametrize("name", (CLIENT, K2))
@pytest.mark.parametrize("deployment", HOSTED)
def test_unset_hosted_stays_off_despite_true_setting(
    settings, monkeypatch, name, deployment
):
    _unset(settings, monkeypatch, deployment)
    setattr(settings, name, True)
    assert mcp_features.enabled(name) is False


@pytest.mark.parametrize("name", (CLIENT, K2))
@pytest.mark.parametrize("deployment", ("local", "US"))
@pytest.mark.parametrize("value", ("false", "0", "off", "no", "", " FALSE ", "garbage"))
def test_explicit_off_or_malformed_disables(
    settings, monkeypatch, name, deployment, value
):
    _unset(settings, monkeypatch, deployment)
    monkeypatch.setenv(name, value)
    setattr(settings, name, True)
    assert mcp_features.enabled(name) is False


@pytest.mark.parametrize("name", (CLIENT, K2))
@pytest.mark.parametrize("deployment", ("local", "US"))
@pytest.mark.parametrize("value", ("true", "1", "yes", "on", " TRUE "))
def test_explicit_on_enables_even_hosted(settings, monkeypatch, name, deployment, value):
    _unset(settings, monkeypatch, deployment)
    monkeypatch.setenv(name, value)
    assert mcp_features.enabled(name) is True


def test_capabilities_report_both_on_by_default(settings, monkeypatch):
    _unset(settings, monkeypatch)
    caps = mcp_features.capabilities()
    assert caps["client_oauth"] is True
    assert caps["k2_apps"] is True


def _register(client, body):
    return client.post(REGISTER, json.dumps(body), content_type="application/json")


def _token(client, **form):
    return client.post(
        TOKEN, urlencode(form), content_type="application/x-www-form-urlencoded"
    )


@pytest.mark.django_db
def test_client_oauth_sign_in_end_to_end_with_no_flag_set(
    settings, monkeypatch, client, auth_client, organization
):
    """Discovery, registration, PKCE authorize, consent, token, then the token
    is verified the way the gateway does: against the published keys."""
    _unset(settings, monkeypatch)
    h.org_with_virtual_server(organization, h.VS_A)

    meta = client.get(DISCOVERY)
    assert meta.status_code == 200
    meta = meta.json()
    assert meta["issuer"] == h.ISSUER
    assert meta["code_challenge_methods_supported"] == ["S256"]

    redirect = "http://localhost:33418/callback"
    registered = _register(
        client,
        {
            "client_name": "Fake Claude Desktop",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert registered.status_code == 201, registered.content
    client_id = registered.json()["client_id"]

    verifier, challenge = h.pkce()
    code = h.sign_in(
        client, auth_client, challenge, client_id=client_id, redirect_uri=redirect
    )
    response = _token(
        client,
        grant_type="authorization_code",
        code=code,
        redirect_uri=redirect,
        client_id=client_id,
        code_verifier=verifier,
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["token_type"].lower() == "bearer"

    audience = f"{h.RESOURCE_BASE}/v/{h.VS_A}"
    jwks = client.get("/agentcc/mcp-oauth/jwks.json").json()
    kid = jwt.get_unverified_header(body["access_token"])["kid"]
    jwk = next(k for k in jwks["keys"] if k["kid"] == kid)
    claims = jwt.decode(
        body["access_token"],
        jwt.PyJWK(jwk).key,
        algorithms=["ES256"],
        audience=audience,
        issuer=h.ISSUER,
    )
    assert claims["aud"] == audience


@pytest.mark.django_db
@pytest.mark.parametrize("deployment", ("local", "US"))
def test_explicit_off_hides_every_client_oauth_route(
    settings, monkeypatch, client, deployment
):
    _unset(settings, monkeypatch, deployment)
    monkeypatch.setenv(CLIENT, "false")
    for path in (
        DISCOVERY,
        "/.well-known/openid-configuration/agentcc/mcp-oauth",
        "/agentcc/mcp-oauth/jwks.json",
        "/agentcc/mcp-oauth/authorize",
    ):
        assert client.get(path).status_code == 404, path
    assert _register(client, {"redirect_uris": ["http://localhost:1/cb"]}).status_code == 404
    assert _token(client, grant_type="authorization_code").status_code == 404


@pytest.mark.django_db
def test_hosted_default_hides_routes_until_its_own_turn_on(settings, monkeypatch, client):
    _unset(settings, monkeypatch, "US")
    assert client.get(DISCOVERY).status_code == 404
    monkeypatch.setenv(CLIENT, "true")
    assert client.get(DISCOVERY).status_code == 200
