"""End-to-end tests for the MCP OAuth 2.1 authorization server endpoints."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from django.test import Client
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from agentcc.mcp_oauth import keys, tokens
from agentcc.models.mcp_oauth import (
    AgentccMCPOAuthConsent,
    AgentccMCPOAuthRefreshToken,
)
from agentcc.tests import mcp_oauth_helpers as h

pytestmark = pytest.mark.django_db


def _exchange(web_client: Client, **form_data: str):
    return web_client.post("/agentcc/mcp-oauth/token", data=form_data)


def test_wellknown_metadata_endpoints_and_headers(settings):
    h.configure(settings)
    web = Client()

    for path in (
        "/.well-known/oauth-authorization-server/agentcc/mcp-oauth",
        "/.well-known/openid-configuration/agentcc/mcp-oauth",
        "/agentcc/mcp-oauth/.well-known/openid-configuration",
    ):
        resp = web.get(path)
        assert resp.status_code == 200, path
        assert "max-age=300" in resp["Cache-Control"]
        body = resp.json()
        assert body["issuer"] == h.ISSUER
        assert body["authorization_endpoint"] == f"{h.ISSUER}/authorize"
        assert body["token_endpoint"] == f"{h.ISSUER}/token"
        assert body["jwks_uri"] == f"{h.ISSUER}/jwks.json"
        assert body["registration_endpoint"] == f"{h.ISSUER}/register"
        assert body["revocation_endpoint"] == f"{h.ISSUER}/revoke"
        assert body["code_challenge_methods_supported"] == ["S256"]
        assert body["authorization_response_iss_parameter_supported"] is True
        assert body["client_id_metadata_document_supported"] is True


def test_asgi_routes_agentcc_wellknown_to_django_and_keeps_platform_oauth():
    from tfc import asgi

    django_mock = AsyncMock()
    oauth_mock = AsyncMock()

    async def _run():
        with (
            patch.object(asgi, "_django_app", django_mock),
            patch.object(asgi, "_get_oauth_app", return_value=oauth_mock),
        ):
            for path in (
                "/.well-known/oauth-authorization-server/agentcc/mcp-oauth",
                "/.well-known/openid-configuration/agentcc/mcp-oauth",
            ):
                await asgi.application(
                    {"type": "http", "path": path}, AsyncMock(), AsyncMock()
                )
            await asgi.application(
                {"type": "http", "path": "/.well-known/oauth-authorization-server"},
                AsyncMock(),
                AsyncMock(),
            )

    asyncio.run(_run())
    assert django_mock.await_count == 2
    assert oauth_mock.await_count == 1


def test_authorize_refuses_untrusted_client_and_bad_redirects_without_redirecting(
    settings,
):
    h.configure(settings)
    h.preregistered(redirect_uris=(h.REDIRECT, "http://127.0.0.1/cb"))
    _, challenge = h.pkce()
    web = Client()

    # Unknown client -> 400 HTML, never 302.
    resp = web.get(
        "/agentcc/mcp-oauth/authorize",
        h.authorize_params(challenge, client_id="unknown-client"),
    )
    assert resp.status_code == 400
    assert resp["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in resp["Content-Security-Policy"]
    assert resp["Cache-Control"] == "no-store"

    # Unregistered / hostile redirect URIs -> 400 HTML, never 302.
    for bad_uri in (
        "https://evil.example.test/steal",
        "https://client.example.test/oauth/callback#frag",
        "https://user:pass@client.example.test/oauth/callback",
        "http://client.example.test/oauth/callback",
        "javascript:alert(1)",
        "data:text/html,hi",
        "file:///etc/passwd",
    ):
        resp = web.get(
            "/agentcc/mcp-oauth/authorize",
            h.authorize_params(challenge, redirect_uri=bad_uri),
        )
        assert resp.status_code == 400, bad_uri
        assert resp["X-Frame-Options"] == "DENY"

    # Overlong state -> 400 HTML, never 302.
    resp = web.get(
        "/agentcc/mcp-oauth/authorize",
        h.authorize_params(challenge, state="x" * 2049),
    )
    assert resp.status_code == 400


def test_authorize_loopback_arbitrary_port_and_pkce_validation(settings):
    h.configure(settings)
    h.preregistered(redirect_uris=("http://127.0.0.1/cb", h.REDIRECT))
    _, challenge = h.pkce()
    web = Client()

    # RFC 8252 section 7.3: loopback redirect may pick any port at sign-in.
    req_id = h.start(web, challenge, redirect_uri="http://127.0.0.1:54321/cb")
    assert len(req_id) >= 20

    # PKCE plain or malformed challenge -> error redirect carrying iss & state.
    for overrides, expected_err in (
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"resource": "https://other.example.test/mcp"}, "invalid_target"),
        ({"scope": "mcp:admin"}, "invalid_scope"),
    ):
        resp = web.get(
            "/agentcc/mcp-oauth/authorize",
            h.authorize_params(challenge, **overrides),
        )
        assert resp.status_code == 302, overrides
        q = h.query_of(resp["Location"])
        assert q["error"] == expected_err
        assert q["iss"] == h.ISSUER
        assert q["state"] == "fake-state-123"


def test_pending_request_single_owner_and_single_decision(settings):
    h.configure(settings)
    h.preregistered()
    org = h.new_org("Acme")
    h.org_with_virtual_server(org, h.VS_A)
    _, alice_api = h.member(org, name="Alice")
    _, bob_api = h.member(org, name="Bob")
    _, challenge = h.pkce()
    web = Client()

    req_id = h.start(web, challenge)

    # Alice opens first and owns it.
    first = alice_api.get(h.consent_path(req_id))
    assert first.status_code == 200
    assert first["Cache-Control"] == "no-store"
    assert first.json()["result"]["client"]["client_id"] == h.CLIENT_ID
    assert first.json()["result"]["virtual_server"] == h.VS_A

    # Bob cannot read or decide Alice's pending request.
    assert bob_api.get(h.consent_path(req_id)).status_code == 404
    assert (
        bob_api.post(
            h.consent_path(req_id), {"decision": "approve"}, format="json"
        ).status_code
        == 404
    )

    # Alice denies -> access_denied redirect, and second decision returns 404.
    denied = alice_api.post(h.consent_path(req_id), {"decision": "deny"}, format="json")
    assert denied.status_code == 200
    q = h.query_of(denied.json()["result"]["redirect_to"])
    assert q["error"] == "access_denied"
    assert q["iss"] == h.ISSUER
    assert (
        alice_api.post(
            h.consent_path(req_id), {"decision": "approve"}, format="json"
        ).status_code
        == 404
    )


def test_full_code_exchange_jwks_verify_refresh_rotation_and_reuse_revocation(
    settings,
):
    h.configure(settings)
    h.preregistered()
    org = h.new_org("Acme")
    h.org_with_virtual_server(org, h.VS_A)
    alice, alice_api = h.member(org, name="Alice")
    verifier, challenge = h.pkce()
    web = Client()

    code = h.sign_in(web, alice_api, challenge, scope="mcp:tools mcp:resources")

    # Wrong PKCE verifier is rejected without burning a valid grant if we test
    # after? Note: take_code consumes the code on first presentation (RFC 6749).
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        resp = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=code,
            redirect_uri=h.REDIRECT,
            code_verifier=verifier,
        )
    assert resp.status_code == 200, resp.content
    assert resp["Cache-Control"] == "no-store"
    payload = resp.json()
    assert payload["token_type"] == "Bearer"
    assert payload["expires_in"] == 900
    assert payload["scope"] == "mcp:tools mcp:resources"
    refresh_1 = payload["refresh_token"]

    # Verify access token signature against JWKS endpoint.
    jwks_resp = web.get("/agentcc/mcp-oauth/jwks.json")
    assert jwks_resp.status_code == 200
    jwk_list = jwks_resp.json()["keys"]
    assert len(jwk_list) == 1
    public_key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk_list[0]))
    claims = jwt.decode(
        payload["access_token"],
        public_key,
        algorithms=["ES256"],
        audience=f"{h.RESOURCE_BASE}/v/{h.VS_A}",
        issuer=h.ISSUER,
    )
    assert claims["sub"] == str(alice.pk)
    assert claims["org_id"] == str(org.id)
    assert claims["client_id"] == h.CLIENT_ID
    assert claims["typ"] == "futureagi-mcp-access"

    # Refresh token rotates and supports scope downscoping.
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        r2 = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=refresh_1,
            scope="mcp:tools",
        )
    assert r2.status_code == 200, r2.content
    refresh_2 = r2.json()["refresh_token"]
    assert refresh_2 != refresh_1
    assert r2.json()["scope"] == "mcp:tools"

    # Scope escalation is refused.
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        escalated = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=refresh_2,
            scope="mcp:tools mcp:prompts",
        )
    assert escalated.status_code == 400
    assert escalated.json()["error"] == "invalid_scope"

    # Reusing rotated refresh_1 triggers family revocation -> refresh_2 also dead!
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        reused = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=refresh_1,
        )
    assert reused.status_code == 400
    assert reused.json()["error"] == "invalid_grant"

    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        after_revoke = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=refresh_2,
        )
    assert after_revoke.status_code == 400
    assert after_revoke.json()["error"] == "invalid_grant"
    assert (
        AgentccMCPOAuthRefreshToken.objects.filter(revoked_at__isnull=True).count() == 0
    )


def test_code_reuse_revokes_family_and_bad_pkce_rejected(settings):
    h.configure(settings)
    h.preregistered()
    org = h.new_org("Acme")
    h.org_with_virtual_server(org, h.VS_A)
    _, alice_api = h.member(org, name="Alice")
    web = Client()

    # Bad PKCE verifier fails exchange.
    _, bad_challenge = h.pkce()
    bad_code = h.sign_in(web, alice_api, bad_challenge)
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        bad_resp = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=bad_code,
            redirect_uri=h.REDIRECT,
            code_verifier="a" * 48,
        )
    assert bad_resp.status_code == 400
    assert bad_resp.json()["error"] == "invalid_grant"

    # Valid exchange followed by code replay revokes the issued refresh token.
    verifier, challenge = h.pkce()
    code = h.sign_in(web, alice_api, challenge)
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        ok = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=code,
            redirect_uri=h.REDIRECT,
            code_verifier=verifier,
        )
        assert ok.status_code == 200
        refresh_tok = ok.json()["refresh_token"]

        replay = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=code,
            redirect_uri=h.REDIRECT,
            code_verifier=verifier,
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        after = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=refresh_tok,
        )
        assert after.status_code == 400


def test_membership_removal_and_rfc7009_revocation_and_expiry(settings):
    h.configure(settings)
    h.preregistered()
    other_client = h.preregistered(client_id="other-client")
    org = h.new_org("Acme")
    h.org_with_virtual_server(org, h.VS_A)
    alice, alice_api = h.member(org, name="Alice")
    web = Client()

    # 1. RFC 7009 revocation: another client gets 200 without revoking Alice's token.
    v1, c1 = h.pkce()
    code1 = h.sign_in(web, alice_api, c1)
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        tok1 = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=code1,
            redirect_uri=h.REDIRECT,
            code_verifier=v1,
        ).json()["refresh_token"]

    cross = web.post(
        "/agentcc/mcp-oauth/revoke",
        {"client_id": other_client.client_id, "token": tok1},
    )
    assert cross.status_code == 200
    assert (
        AgentccMCPOAuthRefreshToken.objects.filter(
            token_hash=tokens.hash_token(tok1), revoked_at__isnull=True
        ).count()
        == 1
    )

    # Owning client revokes -> family revoked.
    own = web.post(
        "/agentcc/mcp-oauth/revoke", {"client_id": h.CLIENT_ID, "token": tok1}
    )
    assert own.status_code == 200
    assert (
        AgentccMCPOAuthRefreshToken.objects.filter(
            token_hash=tokens.hash_token(tok1), revoked_at__isnull=True
        ).count()
        == 0
    )

    # 2. Deactivating org membership invalidates refresh.
    v2, c2 = h.pkce()
    code2 = h.sign_in(web, alice_api, c2)
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        tok2 = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=code2,
            redirect_uri=h.REDIRECT,
            code_verifier=v2,
        ).json()["refresh_token"]

    OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org
    ).update(is_active=False)
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        denied = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=tok2,
        )
    assert denied.status_code == 400
    assert denied.json()["error"] == "invalid_grant"

    # 3. Expired refresh token is rejected.
    OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org
    ).update(is_active=True)
    v3, c3 = h.pkce()
    code3 = h.sign_in(web, alice_api, c3)
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        tok3 = _exchange(
            web,
            grant_type="authorization_code",
            client_id=h.CLIENT_ID,
            code=code3,
            redirect_uri=h.REDIRECT,
            code_verifier=v3,
        ).json()["refresh_token"]
    AgentccMCPOAuthRefreshToken.objects.filter(
        token_hash=tokens.hash_token(tok3)
    ).update(expires_at=timezone.now() - timedelta(seconds=1))
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        expired = _exchange(
            web,
            grant_type="refresh_token",
            client_id=h.CLIENT_ID,
            refresh_token=tok3,
        )
    assert expired.status_code == 400
    assert expired.json()["error"] == "invalid_grant"
    assert AgentccMCPOAuthConsent.objects.filter(user=alice, organization=org).exists()
    assert keys.active_key() is not None


def test_raw_refresh_token_and_secret_are_never_logged(settings, caplog):
    h.configure(settings)
    h.preregistered()
    org = h.new_org("LogCheck Org")
    h.org_with_virtual_server(org, h.VS_A)
    _, alice_api = h.member(org, name="Alice")
    verifier, challenge = h.pkce()
    web = Client()

    with caplog.at_level("DEBUG"):
        code = h.sign_in(web, alice_api, challenge)
        with patch("agentcc.mcp_oauth.keys.push_if_due"):
            tok_resp = _exchange(
                web,
                grant_type="authorization_code",
                client_id=h.CLIENT_ID,
                code=code,
                redirect_uri=h.REDIRECT,
                code_verifier=verifier,
            )
            assert tok_resp.status_code == 200
            raw_refresh = tok_resp.json()["refresh_token"]
            raw_access = tok_resp.json()["access_token"]
            # Trigger reuse warning path and confirm raw token is not logged.
            r2 = _exchange(
                web,
                grant_type="refresh_token",
                client_id=h.CLIENT_ID,
                refresh_token=raw_refresh,
            )
            assert r2.status_code == 200
            replay = _exchange(
                web,
                grant_type="refresh_token",
                client_id=h.CLIENT_ID,
                refresh_token=raw_refresh,
            )
            assert replay.status_code == 400

    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert raw_refresh not in combined_logs
    assert raw_access not in combined_logs
    assert code not in combined_logs
