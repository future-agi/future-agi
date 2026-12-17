from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient

from accounts.authentication import decode_token, generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.saml_credential import SamlCredentialInvalid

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


def test_recent_saml_token_skips_touch_and_checks_provider(
    idp_a, make_saml_token, saml_tenants
):
    row, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)
    issued = row.last_used_at
    assert decode_token(token)[2].org_id == saml_tenants.org_a.pk
    row.refresh_from_db()
    assert row.last_used_at == issued

    idp_a.is_enabled = False
    idp_a.save(update_fields=["is_enabled"])
    with pytest.raises(SamlCredentialInvalid):
        decode_token(token)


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


@pytest.mark.parametrize(
    "path,field",
    [
        ("/accounts/organizations/create/", "organization_name"),
        ("/accounts/organizations/new/", "name"),
    ],
)
def test_saml_session_cannot_create_organization(
    idp_a, make_saml_token, saml_tenants, path, field
):
    _, token = make_saml_token(saml_tenants.a1, saml_tenants.org_a, idp_a)
    response = _bearer_client(token).post(path, {field: "Sample"}, format="json")

    assert response.status_code == 403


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


@pytest.mark.parametrize(
    ("action", "method", "start_enabled", "after", "signer"),
    [
        ("enable_key", "post", False, {"enabled": True, "deleted": False}, "a1b"),
        ("disable_key", "post", True, {"enabled": False, "deleted": False}, "a1b"),
        # Deleting a key was already limited to the organization's Owner.
        ("delete_secret_key", "delete", True, {"enabled": True, "deleted": True}, "a1"),
    ],
)
def test_saml_admin_can_switch_and_delete_a_key(
    idp_a, make_saml_token, saml_tenants, action, method, start_enabled, after, signer
):
    """Only a session support started is turned away from these routes; an
    admin (or, to delete, the Owner) who signed in through the organization's
    SSO keeps them."""
    from accounts.models.user import OrgApiKey

    admin = getattr(saml_tenants, signer)
    key = OrgApiKey.no_workspace_objects.create(
        name=f"synthetic-saml-{action}",
        organization=saml_tenants.org_a,
        workspace=saml_tenants.workspace_a,
        type="user",
        user=admin,
        enabled=start_enabled,
    )
    _row, token = make_saml_token(admin, saml_tenants.org_a, idp_a)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token}",
        HTTP_X_ORGANIZATION_ID=str(saml_tenants.org_a.id),
        HTTP_X_WORKSPACE_ID=str(saml_tenants.workspace_a.id),
    )

    response = getattr(client, method)(
        f"/accounts/key/{action}/", {"key_id": str(key.id)}, format="json"
    )

    assert response.status_code == 200, response.content
    key.refresh_from_db()
    assert {"enabled": key.enabled, "deleted": key.deleted} == after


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
