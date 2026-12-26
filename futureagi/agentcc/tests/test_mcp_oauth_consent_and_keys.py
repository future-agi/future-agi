"""Tests for consent tenant isolation, EncryptedAtRestModel, signing keys, and registration host."""

from __future__ import annotations

from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError
from django.test import Client

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.services.sos_service import start_sos_session
from agentcc.mcp_oauth import keys, tokens
from agentcc.models.mcp_oauth import (
    AgentccMCPOAuthConsent,
    AgentccMCPOAuthRefreshToken,
    AgentccMCPOAuthSigningKey,
    AgentccMCPRegistrationHost,
)
from agentcc.services.gateway_admin import mcp_oauth as gateway_mcp_oauth
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests import mcp_oauth_helpers as h
from tfc.constants.levels import Level
from tfc.tests.sign_in import SignedInClient

pytestmark = pytest.mark.django_db


def test_consent_list_and_delete_enforce_org_and_user_isolation(settings):
    h.configure(settings)
    h.preregistered()
    org_a = h.new_org("Org A")
    org_b = h.new_org("Org B")
    h.org_with_virtual_server(org_a, h.VS_A)
    h.org_with_virtual_server(org_b, h.VS_B)

    alice, alice_api = h.member(org_a, level=Level.MEMBER, name="Alice")
    admin, admin_api = h.member(org_a, level=Level.ADMIN, name="Admin")
    bob, bob_api = h.member(org_b, level=Level.ADMIN, name="Bob")
    web = Client()

    # Alice and Admin grant consents in Org A; Bob grants consent in Org B.
    v_a, c_a = h.pkce()
    code_a = h.sign_in(web, alice_api, c_a, resource=f"{h.RESOURCE_BASE}/v/{h.VS_A}")
    with patch("agentcc.mcp_oauth.keys.push_if_due"):
        tok_a = web.post(
            "/agentcc/mcp-oauth/token",
            {
                "grant_type": "authorization_code",
                "client_id": h.CLIENT_ID,
                "code": code_a,
                "redirect_uri": h.REDIRECT,
                "code_verifier": v_a,
            },
        ).json()["refresh_token"]

    _, c_adm = h.pkce()
    h.sign_in(web, admin_api, c_adm, resource=f"{h.RESOURCE_BASE}/v/{h.VS_A}")
    _, c_b = h.pkce()
    h.sign_in(web, bob_api, c_b, resource=f"{h.RESOURCE_BASE}/v/{h.VS_B}")

    alice_consent = AgentccMCPOAuthConsent.objects.get(user=alice, organization=org_a)
    admin_consent = AgentccMCPOAuthConsent.objects.get(user=admin, organization=org_a)
    bob_consent = AgentccMCPOAuthConsent.objects.get(user=bob, organization=org_b)

    # Default scope=self returns ONLY Alice's consent (excludes Admin and Org B).
    resp_self = alice_api.get("/agentcc/mcp-oauth/consents/")
    assert resp_self.status_code == 200
    ids_self = [row["id"] for row in resp_self.json()["result"]]
    assert ids_self == [alice_consent.pk]
    assert admin_consent.pk not in ids_self
    assert bob_consent.pk not in ids_self

    # Non-admin member cannot request scope=organization -> 403 GATEWAY_ADMIN_ONLY.
    resp_member_org = alice_api.get("/agentcc/mcp-oauth/consents/?scope=organization")
    assert resp_member_org.status_code == 403

    # Org Admin sees both Org A consents (with can_revoke=False on Alice's), NEVER Org B.
    resp_admin_org = admin_api.get("/agentcc/mcp-oauth/consents/?scope=organization")
    assert resp_admin_org.status_code == 200
    rows_by_id = {row["id"]: row for row in resp_admin_org.json()["result"]}
    assert set(rows_by_id.keys()) == {alice_consent.pk, admin_consent.pk}
    assert bob_consent.pk not in rows_by_id
    assert rows_by_id[admin_consent.pk]["can_revoke"] is True
    assert rows_by_id[alice_consent.pk]["can_revoke"] is False

    # Admin cannot DELETE Alice's consent, and Bob cannot DELETE Alice's consent.
    assert (
        admin_api.delete(f"/agentcc/mcp-oauth/consents/{alice_consent.pk}/").status_code
        == 404
    )
    assert (
        bob_api.delete(f"/agentcc/mcp-oauth/consents/{alice_consent.pk}/").status_code
        == 404
    )

    # Alice revokes her own consent -> consent AND refresh token family are revoked.
    del_resp = alice_api.delete(f"/agentcc/mcp-oauth/consents/{alice_consent.pk}/")
    assert del_resp.status_code == 200
    assert del_resp.json()["result"] == {"revoked": True}
    alice_consent.refresh_from_db()
    assert alice_consent.revoked_at is not None
    assert (
        AgentccMCPOAuthRefreshToken.objects.filter(
            token_hash=tokens.hash_token(tok_a), revoked_at__isnull=True
        ).count()
        == 0
    )


def test_only_the_persons_own_sign_in_reads_or_decides_a_consent_request(settings):
    h.configure(settings)
    h.preregistered()
    org = h.new_org("Sign-in Org")
    h.org_with_virtual_server(org, h.VS_A)
    alice, _ = h.member(org, name="Alice")
    _, bob_api = h.member(org, name="Bob")
    workspace = Workspace.no_workspace_objects.get(organization=org, is_default=True)
    key = OrgApiKey.no_workspace_objects.create(
        name="alice-key",
        organization=org,
        workspace=workspace,
        type="user",
        user=alice,
        enabled=True,
    )
    with_key = SignedInClient()
    with_key.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    access = start_sos_session(alice, source="test")["access"]
    support = SignedInClient()
    support.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    _, challenge = h.pkce()
    path = h.consent_path(h.start(Client(), challenge))

    for client, code in (
        (with_key, "api_key_not_allowed"),
        (support, "support_session"),
    ):
        for response in (
            client.get(path),
            client.post(path, {"decision": "approve"}, format="json"),
        ):
            assert response.status_code == 403, response.content
            assert response.json()["code"] == code
    assert not AgentccMCPOAuthConsent.objects.filter(organization=org).exists()

    # The refused calls did not claim the request: another person still opens it.
    assert bob_api.get(path).status_code == 200

    # Listing one's own consents keeps the reach it had.
    listed = with_key.get("/agentcc/mcp-oauth/consents/")
    assert listed.status_code == 200, listed.content
    assert listed.json()["result"] == []


def test_signing_key_encrypted_at_rest_rotation_and_jwks_excludes_private_members():
    # Plaintext and fake enc:: prefix are refused before DB write.
    for bad_secret in ("-----BEGIN PRIVATE KEY-----", "enc::not-a-valid-fernet-token"):
        with pytest.raises(ValidationError):
            AgentccMCPOAuthSigningKey.objects.create(
                kid=f"bad-{hash(bad_secret)}",
                encrypted_private=bad_secret,
                public_jwk={"kty": "EC"},
            )

    with patch("agentcc.mcp_oauth.keys.push", return_value=True):
        k1 = keys.create_key()
        k2 = keys.rotate()
        k3 = keys.rotate()

    k1.refresh_from_db()
    k2.refresh_from_db()
    k3.refresh_from_db()
    assert k1.status == AgentccMCPOAuthSigningKey.Status.RETIRED
    assert k2.status == AgentccMCPOAuthSigningKey.Status.RETIRING
    assert k3.status == AgentccMCPOAuthSigningKey.Status.ACTIVE

    jwks_doc = keys.jwks()
    kids = [entry["kid"] for entry in jwks_doc["keys"]]
    assert kids == [k3.kid, k2.kid]
    assert k1.kid not in kids
    for entry in jwks_doc["keys"]:
        for forbidden in ("d", "p", "q", "dp", "dq", "qi", "k", "oth"):
            assert forbidden not in entry


def test_gateway_admin_push_keys_validation_and_private_key_refusal():
    # Invalid schema refused before HTTP call.
    with pytest.raises(GatewayClientError, match="mcp-oauth-keys-push-v1"):
        gateway_mcp_oauth.push_keys({"issuer": "", "version": 0, "keys": []})

    # Private JWK member refused before HTTP call.
    with pytest.raises(GatewayClientError, match="private key"):
        gateway_mcp_oauth.push_keys(
            {
                "issuer": h.ISSUER,
                "version": 1,
                "keys": [{"kty": "EC", "kid": "k1", "d": "secret-private-scalar"}],
            }
        )

    # Successful 200 push and non-2xx error mapping.
    good_payload = {
        "issuer": h.ISSUER,
        "version": 1,
        "keys": [{"kty": "EC", "kid": "k1", "crv": "P-256", "x": "abc", "y": "def"}],
    }
    ok_resp = MagicMock(status_code=200)
    with patch("httpx.Client.request", return_value=ok_resp):
        gateway_mcp_oauth.push_keys(good_payload)

    fail_resp = MagicMock(status_code=503)
    with patch("httpx.Client.request", return_value=fail_resp):
        with pytest.raises(GatewayClientError) as exc_info:
            gateway_mcp_oauth.push_keys(good_payload)
        assert exc_info.value.status_code == 503


def test_management_command_rotate_push_and_never_prints_private_key(settings):
    h.configure(settings)
    out = StringIO()
    with patch("agentcc.mcp_oauth.keys.push", return_value=True):
        call_command("agentcc_mcp_oauth_keys", "--rotate", "--push", stdout=out)
    text = out.getvalue()
    assert "rotated: new active key" in text
    assert "pushed version" in text
    assert "BEGIN PRIVATE KEY" not in text
    assert "enc::" not in text

    # Failed push exits 1 cleanly.
    err = StringIO()
    with patch(
        "agentcc.mcp_oauth.keys.push",
        side_effect=GatewayClientError("gateway unreachable", status_code=503),
    ):
        with pytest.raises(SystemExit) as exc:
            call_command(
                "agentcc_mcp_oauth_keys", "--push", stdout=StringIO(), stderr=err
            )
        assert exc.value.code == 1
        assert "push failed:" in err.getvalue()


def test_registration_host_unique_per_org_and_server():
    org_a = h.new_org("Org A")
    org_b = h.new_org("Org B")
    user, _ = h.member(org_a)

    row = AgentccMCPRegistrationHost.objects.create(
        organization=org_a,
        server_id="srv_1",
        host="auth.example.test:8443",
        confirmed_by=user,
    )
    assert "srv_1" in str(row)

    # Same server_id in another org is allowed.
    AgentccMCPRegistrationHost.objects.create(
        organization=org_b,
        server_id="srv_1",
        host="auth.example.test",
    )

    # Duplicate (organization, server_id) violates unique constraint.
    with pytest.raises(IntegrityError):
        AgentccMCPRegistrationHost.objects.create(
            organization=org_a,
            server_id="srv_1",
            host="other.example.test",
        )
