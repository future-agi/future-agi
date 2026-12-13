"""A person's sign-in methods are managed from that person's own sign-in.

An organization API key acts for a person, so it is refused on every route
that lists, adds, changes or removes a passkey or an authenticator app.
"""

from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.exceptions import PermissionDenied

from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import OrgApiKey
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.permissions import RequiresPersonalSignIn

REFUSAL_CODE = "api_key_session"


def _key(organization, workspace, user, key_type):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user if key_type == "user" else None,
    )


def _with_key(client, key):
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def test_permission_refuses_a_request_made_with_an_api_key():
    request = SimpleNamespace(org_api_key=object())

    with pytest.raises(PermissionDenied) as refused:
        RequiresPersonalSignIn().has_permission(request, view=None)

    assert refused.value.get_codes() == REFUSAL_CODE


def test_permission_allows_a_persons_own_sign_in():
    request = SimpleNamespace()

    assert RequiresPersonalSignIn().has_permission(request, view=None) is True


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("key_type", ["system", "user"])
@pytest.mark.parametrize(
    "path",
    ["/accounts/passkey/register/options/", "/accounts/passkey/register/verify/"],
)
def test_api_key_cannot_register_a_passkey(
    api_client, user, organization, workspace, key_type, path
):
    key = _key(organization, workspace, user, key_type)

    response = _with_key(api_client, key).post(path, {}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    assert not WebAuthnCredential.objects.filter(user=user).exists()


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("method", ["patch", "delete"])
def test_api_key_cannot_change_or_remove_a_passkey(
    api_client, user, organization, workspace, method
):
    passkey = WebAuthnCredential.objects.create(
        user=user,
        name="Original",
        credential_id="credential-id",
        public_key="public-key",
        sign_count=0,
    )
    key = _key(organization, workspace, user, "user")

    response = getattr(_with_key(api_client, key), method)(
        f"/accounts/passkeys/{passkey.id}/", {"name": "Renamed"}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    passkey.refresh_from_db()
    assert passkey.name == "Original"


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("key_type", ["system", "user"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/accounts/2fa/totp/setup/"),
        ("post", "/accounts/2fa/totp/confirm/"),
        ("delete", "/accounts/2fa/totp/"),
        ("post", "/accounts/2fa/recovery-codes/regenerate/"),
    ],
)
def test_api_key_cannot_manage_an_authenticator_app(
    api_client, user, organization, workspace, key_type, method, path
):
    key = _key(organization, workspace, user, key_type)

    response = getattr(_with_key(api_client, key), method)(path, {}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    assert not UserTOTPDevice.objects.filter(user=user).exists()


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_cannot_list_passkeys(api_client, user, organization, workspace):
    key = _key(organization, workspace, user, "user")

    response = _with_key(api_client, key).get("/accounts/passkeys/")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()


@pytest.mark.integration
@pytest.mark.django_db
def test_a_signed_in_person_still_reaches_passkey_registration(signed_in_client):
    # The person's own sign-in: a forced login is how a connected app's call
    # arrives, and passkey registration refuses that too.
    response = signed_in_client.post(
        "/accounts/passkey/register/options/", {}, format="json"
    )

    assert REFUSAL_CODE not in response.content.decode()
    assert response.status_code != status.HTTP_403_FORBIDDEN
