"""Every issuer of access rows still signs in, and a reset row does not.

Password, second-step, SOS, marketplace and refresh rows come from the real
issuing code. The OAuth and SAML rows are built in the shape their callbacks
store, so a change to those callbacks is not covered here."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import (
    decode_token,
    generate_encrypted_message,
)
from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)

PASSWORD = "testpassword123"


def _access_row(user, **fields) -> AuthToken:
    values: dict = {
        "user": user,
        "auth_type": AuthTokenType.ACCESS.value,
        "is_active": True,
        "last_used_at": timezone.now(),
        **fields,
    }
    return AuthToken.objects.create(**values)


def _bearer(user, row) -> str:
    """The token naming ``row`` as a sign-in, and as a reset link was before
    links carried a purpose: the same two ids."""
    payload: dict[str, str] = {"user_id": str(user.id), "id": str(row.id)}
    return generate_encrypted_message(payload)


def _password_sign_in(api_client, user) -> dict:
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": PASSWORD},
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _refresh_exchange(api_client, refresh: str) -> str:
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        response = api_client.post(
            "/accounts/token/refresh/", {"refresh": refresh}, format="json"
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["access"]


def _saml_row(user) -> AuthToken:
    from saml2_auth.models import SAMLMetadataModel

    idp = SAMLMetadataModel.objects.create(
        id=str(uuid4()),
        organization=user.organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=str(uuid4()),
    )
    return _access_row(
        user,
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=user.organization,
        origin_idp=idp,
        origin_idp_generation=idp.security_generation,
    )


def _issued_access(issuer: str, api_client, user) -> str:
    """The access token each issuer hands out. Most are minted by the issuer's
    own code; the OAuth sign-in and SAML rows are built here in the shape
    their views create, since those flows need an outside identity provider."""
    if issuer == "password_sign_in":
        return _password_sign_in(api_client, user)["access"]
    if issuer == "issue_tokens":
        # Second factor, passkey and self-hosted signup all end here.
        from accounts.services.token_service import issue_tokens

        return issue_tokens(user)["access"]
    if issuer == "support_session":
        from accounts.services.sos_service import start_sos_session

        return start_sos_session(user, source="test")["access"]
    if issuer == "aws_marketplace":
        from accounts.aws_marketplace_utils import (
            _create_access_token,
            _create_refresh_token,
        )

        _create_refresh_token(user)
        return _create_access_token(user)
    if issuer == "refresh_exchange":
        return _refresh_exchange(
            api_client, _password_sign_in(api_client, user)["refresh"]
        )
    if issuer == "oauth_sign_in":
        # Google, GitHub and Microsoft sign-in create the access row alone.
        return _bearer(user, _access_row(user))
    if issuer == "saml":
        return _bearer(user, _saml_row(user))
    raise AssertionError(issuer)


ISSUERS: list[str] = [
    "password_sign_in",
    "issue_tokens",
    "support_session",
    "aws_marketplace",
    "refresh_exchange",
    "oauth_sign_in",
    "saml",
]


@pytest.mark.integration
@pytest.mark.django_db
class TestEveryIssuerStillSignsIn:
    @pytest.mark.parametrize("issuer", ISSUERS)
    def test_the_issued_access_token_signs_in(self, issuer, api_client, user):
        token: str = _issued_access(issuer, api_client, user)

        signed_in, _token, _scope = decode_token(token)

        assert signed_in.pk == user.pk

    def test_a_marked_reset_row_does_not(self, user):
        row = _access_row(user, auth_origin=PASSWORD_RESET_ORIGIN)

        with pytest.raises(AuthenticationFailed):
            decode_token(_bearer(user, row))
