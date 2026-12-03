from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.user import OrgApiKey
from accounts.models.webauthn_credential import WebAuthnCredential
from saml2_auth.models import SAMLMetadataModel

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(params=[False, True], ids=["healthy-cache", "token-cache-outage"])
def token_cache_outage(request):
    if not request.param:
        yield
        return
    with patch("accounts.authentication.cache") as cache:
        cache.get.side_effect = RedisTimeoutError("transport unavailable")
        yield
        cache.set.assert_not_called()


def _bearer_client(token: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def test_saml_token_explicit_b_selector_denied(
    idp_a, make_saml_token, saml_tenants, token_cache_outage
):
    """A token issued for A cannot choose B through request selectors."""

    _row, token = make_saml_token(saml_tenants.ab, saml_tenants.org_a, idp_a)
    response = _bearer_client(token).get(
        "/accounts/organizations/",
        HTTP_X_ORGANIZATION_ID=str(saml_tenants.org_b.id),
    )

    assert response.status_code == 403
    assert "saml_scope_conflict" in response.content.decode()


def test_saml_session_cannot_rename_passkey(idp_a, make_saml_token, saml_tenants):
    _row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)
    passkey = WebAuthnCredential.objects.create(
        user=saml_tenants.a1,
        name="Original",
        credential_id="credential-id",
        public_key="public-key",
        sign_count=0,
    )

    response = _bearer_client(token).patch(
        f"/accounts/passkeys/{passkey.id}/",
        {"name": "Renamed"},
        format="json",
    )

    assert response.status_code == 403
    assert "saml_scoped_session" in response.content.decode()
    passkey.refresh_from_db()
    assert passkey.name == "Original"


def test_saml_session_cannot_mint_user_api_key(idp_a, make_saml_token, saml_tenants):
    _row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)

    response = _bearer_client(token).post(
        "/accounts/key/generate_secret_key/",
        {"key_name": "saml-must-not-mint"},
        format="json",
    )

    assert response.status_code == 403
    assert "saml_scoped_session" in response.content.decode()


def test_saml_session_cannot_reenable_a_user_api_key(
    idp_a, make_saml_token, saml_tenants
):
    _row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)
    disabled = OrgApiKey.no_workspace_objects.create(
        name="synthetic-turned-off-key",
        organization=saml_tenants.org_a,
        workspace=saml_tenants.workspace_a,
        type="user",
        user=saml_tenants.a1,
        enabled=False,
    )

    response = _bearer_client(token).post(
        "/accounts/key/enable_key/", {"key_id": str(disabled.id)}, format="json"
    )

    assert response.status_code == 403
    assert "saml_scoped_session" in response.content.decode()
    disabled.refresh_from_db()
    assert disabled.enabled is False


def _assert_not_refused_for_how_it_signed_in(response):
    body = response.content.decode()
    assert "saml_scoped_session" not in body, body
    assert "api_key_not_allowed" not in body, body


def test_saml_admin_session_can_change_the_idp(idp_a, make_saml_token, saml_tenants):
    """An admin who signed in through the organization's IdP manages it."""
    _row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)

    response = _bearer_client(token).put(
        f"/saml2_auth/idp-uploads/{idp_a.id}/",
        {
            "name": "saml-admin-edit",
            "identity_type": str(idp_a.identity_type),
            "is_enabled": "true",
            "file": SimpleUploadedFile(
                "idp.xml", idp_a.meta.encode(), content_type="application/xml"
            ),
        },
        format="multipart",
    )

    _assert_not_refused_for_how_it_signed_in(response)
    assert response.status_code == 200, response.content
    idp_a.refresh_from_db()
    assert idp_a.name == "saml-admin-edit"
    assert idp_a.is_enabled is True
    assert idp_a.deleted is False


def test_saml_admin_session_can_remove_the_idp(idp_a, make_saml_token, saml_tenants):
    _row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)

    response = _bearer_client(token).delete(f"/saml2_auth/idp-uploads/{idp_a.id}/")

    _assert_not_refused_for_how_it_signed_in(response)
    assert response.status_code == 200, response.content
    idp_a.refresh_from_db(from_queryset=SAMLMetadataModel.all_objects)
    assert idp_a.deleted is True


def test_saml_admin_session_can_change_the_two_factor_policy(
    idp_a, make_saml_token, saml_tenants
):
    organization = saml_tenants.org_a
    organization.require_2fa = False
    organization.require_2fa_grace_period_days = 7
    organization.save(update_fields=["require_2fa", "require_2fa_grace_period_days"])
    _row, token = make_saml_token(saml_tenants.a1, organization, idp_a)

    response = _bearer_client(token).put(
        "/accounts/organization/2fa-policy/",
        {"require_2fa": False, "require_2fa_grace_period_days": 10},
        format="json",
    )

    _assert_not_refused_for_how_it_signed_in(response)
    assert response.status_code == 200, response.content
    organization.refresh_from_db()
    assert organization.require_2fa is False
    assert organization.require_2fa_grace_period_days == 10


def test_revocation_after_issuance(
    idp_a, make_saml_token, saml_tenants, token_cache_outage
):
    """Warm cache state must not revive an inactive SAML credential."""

    row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)
    client = _bearer_client(token)
    warm = client.get("/accounts/organizations/current/")
    assert warm.status_code == 200
    row.is_active = False
    row.save(update_fields=["is_active"])

    revoked = client.get("/accounts/organizations/current/")

    assert revoked.status_code == 401
    assert "token_inactive" in revoked.content.decode()


def test_revoke_unscoped_tokens_ends_cached_sessions(saml_tenants):
    """A legacy session already in the token cache stops working once revoked."""

    row = AuthToken.no_workspace_objects.create(
        user=saml_tenants.a1,
        auth_type=AuthTokenType.ACCESS.value,
        last_used_at=timezone.now(),
        is_active=True,
    )
    token = generate_encrypted_message(
        {"user_id": str(saml_tenants.a1.id), "id": str(row.id)}
    )
    client = _bearer_client(token)
    assert client.get("/accounts/organizations/current/").status_code == 200

    call_command(
        "revoke_unscoped_tokens",
        created_before=(timezone.now() + timedelta(seconds=1)).isoformat(),
    )

    assert client.get("/accounts/organizations/current/").status_code == 401
