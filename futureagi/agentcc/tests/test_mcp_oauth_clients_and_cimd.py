"""Tests for DCR, CIMD (SSRF-guarded via mcp_safe_fetch), and client auth."""

from __future__ import annotations

import base64
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
import urllib3
from django.test import Client
from django.utils import timezone

from agentcc.mcp_oauth import cimd, clients, dcr
from agentcc.models.mcp_oauth import AgentccMCPOAuthClient
from agentcc.services import mcp_safe_fetch
from agentcc.tests import mcp_oauth_helpers as h

pytestmark = pytest.mark.django_db

CIMD_URL = "https://client.example.test/oauth/client.json"


def _fetch_resp(status: int, body: object, url: str = CIMD_URL):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return mcp_safe_fetch.FetchResponse(
        status=status,
        headers=urllib3.HTTPHeaderDict({"Content-Type": "application/json"}),
        content=raw,
        url=url,
    )


def _basic_header(client_id: str, secret: str) -> str:
    encoded = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return f"Basic {encoded}"


def test_dcr_register_confidential_and_public_and_client_auth(settings):
    h.configure(settings)
    web = Client()

    # Confidential client (client_secret_basic default).
    resp = web.post(
        "/agentcc/mcp-oauth/register",
        data=json.dumps(
            {
                "client_name": "My MCP Tool",
                "redirect_uris": ["https://app.example.test/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
            }
        ),
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    data = resp.json()
    assert data["client_id"].startswith("mcpc_")
    assert data["client_secret"]
    assert data["application_type"] == "web"
    assert data["token_endpoint_auth_method"] == "client_secret_basic"

    # Bad secret fails with 401 + WWW-Authenticate.
    bad_auth = web.post(
        "/agentcc/mcp-oauth/token",
        {"grant_type": "authorization_code", "code": "nope"},
        HTTP_AUTHORIZATION=_basic_header(data["client_id"], "wrong-secret"),
    )
    assert bad_auth.status_code == 401
    assert "Basic" in bad_auth["WWW-Authenticate"]

    # Mismatched client_id between Basic header and body fails with 400.
    mismatch = web.post(
        "/agentcc/mcp-oauth/token",
        {
            "grant_type": "authorization_code",
            "client_id": "other-id",
            "code": "nope",
        },
        HTTP_AUTHORIZATION=_basic_header(data["client_id"], data["client_secret"]),
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["error"] == "invalid_request"

    # Public native client with loopback redirect has no client_secret.
    pub = web.post(
        "/agentcc/mcp-oauth/register",
        data=json.dumps(
            {
                "redirect_uris": ["http://127.0.0.1/callback"],
                "token_endpoint_auth_method": "none",
            }
        ),
        content_type="application/json",
    )
    assert pub.status_code == 201
    assert pub.json()["application_type"] == "native"
    assert "client_secret" not in pub.json()


def test_dcr_rejects_invalid_metadata_and_purges_unused(settings):
    h.configure(settings)
    web = Client()

    for bad_body, expected_error in (
        (
            {"client_id": "forged", "redirect_uris": [h.REDIRECT]},
            "invalid_client_metadata",
        ),
        ({"redirect_uris": []}, "invalid_redirect_uri"),
        (
            {"redirect_uris": ["http://127.0.0.1/cb"], "application_type": "web"},
            "invalid_redirect_uri",
        ),
        (
            {"redirect_uris": [h.REDIRECT], "grant_types": ["client_credentials"]},
            "invalid_client_metadata",
        ),
        (
            {"redirect_uris": [h.REDIRECT], "scope": "mcp:superadmin"},
            "invalid_client_metadata",
        ),
    ):
        resp = web.post(
            "/agentcc/mcp-oauth/register",
            data=json.dumps(bad_body),
            content_type="application/json",
        )
        assert resp.status_code == 400, bad_body
        assert resp.json()["error"] == expected_error

    # Stale unused DCR client (> 30 days) is purged on next registration.
    stale = AgentccMCPOAuthClient.objects.create(
        client_id="mcpc_stale_unused",
        kind=AgentccMCPOAuthClient.Kind.DCR,
        redirect_uris=[h.REDIRECT],
    )
    AgentccMCPOAuthClient.objects.filter(pk=stale.pk).update(
        created_at=timezone.now() - timedelta(days=31)
    )
    dcr.register({"redirect_uris": [h.REDIRECT], "token_endpoint_auth_method": "none"})
    assert not AgentccMCPOAuthClient.objects.filter(pk=stale.pk).exists()


def test_cimd_fetches_via_mcp_safe_fetch_caches_and_handles_ssrf_and_redirects(
    settings,
):
    h.configure(settings)
    valid_doc = {
        "client_id": CIMD_URL,
        "client_name": "Remote MCP Client",
        "redirect_uris": ["https://client.example.test/callback"],
        "token_endpoint_auth_method": "none",
    }

    with patch(
        "agentcc.mcp_oauth.cimd.mcp_safe_fetch.fetch",
        return_value=_fetch_resp(200, valid_doc),
    ) as mock_fetch:
        resolved = clients.resolve(CIMD_URL)
        assert resolved is not None
        assert resolved.name == "Remote MCP Client"
        assert resolved.kind == AgentccMCPOAuthClient.Kind.CIMD
        assert mock_fetch.call_count == 1
        assert mock_fetch.call_args.kwargs["allow_redirects"] is False

        # Cached within REFRESH_AFTER -> does not re-fetch.
        again = clients.resolve(CIMD_URL)
        assert again is not None
        assert mock_fetch.call_count == 1

    # Age past REFRESH_AFTER (< STALE_LIMIT) and simulate SSRF/egress failure -> stale cache fallback.
    AgentccMCPOAuthClient.objects.filter(client_id=CIMD_URL).update(
        last_fetched_at=timezone.now() - timedelta(hours=2)
    )
    with patch(
        "agentcc.mcp_oauth.cimd.mcp_safe_fetch.fetch",
        side_effect=mcp_safe_fetch.EgressRefused("forbidden"),
    ):
        stale_ok = clients.resolve(CIMD_URL)
        assert stale_ok is not None

    # Age past STALE_LIMIT -> SSRF failure refuses client.
    AgentccMCPOAuthClient.objects.filter(client_id=CIMD_URL).update(
        last_fetched_at=timezone.now() - timedelta(days=2)
    )
    with patch(
        "agentcc.mcp_oauth.cimd.mcp_safe_fetch.fetch",
        side_effect=mcp_safe_fetch.EgressRefused("not_allowed"),
    ):
        assert clients.resolve(CIMD_URL) is None


def test_cimd_refuses_redirects_shared_secrets_mismatched_id_and_disallowed_hosts(
    settings,
):
    h.configure(settings)

    # Redirect response refused.
    with patch(
        "agentcc.mcp_oauth.cimd.mcp_safe_fetch.fetch",
        return_value=_fetch_resp(302, b""),
    ):
        with pytest.raises(cimd.DocumentRefused, match="redirects"):
            cimd.fetch(CIMD_URL)

    # Non-200 status refused.
    with patch(
        "agentcc.mcp_oauth.cimd.mcp_safe_fetch.fetch",
        return_value=_fetch_resp(404, b"not found"),
    ):
        with pytest.raises(cimd.DocumentRefused, match="status 404"):
            cimd.fetch(CIMD_URL)

    # Document with mismatched client_id or shared secret refused.
    with pytest.raises(cimd.DocumentRefused, match="differs"):
        cimd.validate(
            CIMD_URL,
            {
                "client_id": "https://other.example.test/c.json",
                "redirect_uris": [h.REDIRECT],
            },
        )
    with pytest.raises(cimd.DocumentRefused, match="shared secret"):
        cimd.validate(
            CIMD_URL,
            {
                "client_id": CIMD_URL,
                "redirect_uris": [h.REDIRECT],
                "token_endpoint_auth_method": "client_secret_basic",
            },
        )

    # Allowed-hosts restriction blocks unlisted host without fetching.
    settings.AGENTCC_MCP_OAUTH_CIMD_ALLOWED_HOSTS = "trusted.example.test"
    with patch("agentcc.mcp_oauth.cimd.mcp_safe_fetch.fetch") as mock_fetch:
        assert cimd.resolve(CIMD_URL) is None
        mock_fetch.assert_not_called()

    # Non-HTTPS or root-path URLs never qualify as CIMD.
    assert not cimd.names_a_document("http://client.example.test/c.json")
    assert not cimd.names_a_document("https://client.example.test/")
    assert not cimd.names_a_document("https://client.example.test/c.json?x=1")
    assert not cimd.names_a_document("https://client.example.test/c.json#frag")


def test_first_party_pre_approved_only_for_https_callback(settings):
    h.configure(settings)
    settings.AGENTCC_MCP_OAUTH_EE_CLIENT_ID = "first-party-app"
    settings.AGENTCC_MCP_OAUTH_EE_REDIRECT_URIS = (
        "https://app.example.test/oauth/cb,http://127.0.0.1/cb"
    )
    resolved = clients.resolve("first-party-app")
    assert resolved is not None
    assert resolved.first_party is True
    assert clients.pre_approved(resolved, "https://app.example.test/oauth/cb") is True
    assert clients.pre_approved(resolved, "http://127.0.0.1/cb") is False
