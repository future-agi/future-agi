"""Every issuer of access rows still signs in, and a reset row does not.

Password, second-step, SOS, refresh, Google/GitHub/Microsoft OAuth callbacks,
and the SAML ACS/complete callback all run their real issuing code (with only
the external identity provider / HTTP transport mocked). AWS Marketplace launch
issues no access row (see test_aws_marketplace_launch)."""

from __future__ import annotations

import base64
import hashlib
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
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
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.handoff_exchange import KIND_SAML, KIND_SSO
from accounts.views.handoff_exchange import _app_origin
from saml2_auth import views as saml_views
from saml2_auth.models import SAMLMetadataModel
from saml2_auth.tests.conftest import bound_attempt, complete, post_acs
from saml2_auth.tests.oauth_helpers import start_oauth_login
from saml2_auth.tests.saml_fixtures import (
    build_idp_metadata,
    create_idp_keypair,
    signed_response,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.settings.settings import get_assertion_url, get_entity_id

PASSWORD = "testpassword123"
_GOOGLE_CLIENT = "synthetic-google-issuer-client"
_MICROSOFT_CLIENT = "synthetic-microsoft-issuer-client"
_GOOGLE_HOST = "google.issuer-test.invalid"
_GITHUB_HOST = "github.issuer-test.invalid"
_GITHUB_API = "https://api.github.issuer-test.invalid"
_MICROSOFT_HOST = "microsoft.issuer-test.invalid"
_GOOGLE_KEYS_URL = "https://keys.google.issuer-test.invalid/certs"
_MICROSOFT_KEYS_URL = "https://keys.microsoft.issuer-test.invalid/keys"
_KID = "synthetic-issuer-sign-in-key"
_CODE = "synthetic-issuer-sign-in-code"
_ACCESS_TOKEN = "synthetic-issuer-sign-in-access"
_DIRECTORY = "3f2a8c1e-5b7d-4e9a-8c6f-1a2b3c4d5e6f"
_OBJECT_ID = "b5c1e7a2-9d3f-4a6b-8e2c-0f1a2b3c4d5e"
_OAUTH_CALLBACKS: dict[str, str] = {
    "google": "auth0_callback",
    "github": "github-callback",
    "microsoft": "microsoft-callback",
}


def _base64_number(number: int) -> str:
    value = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def oauth_signing_key() -> tuple[bytes, dict[str, str]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    public = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": _KID,
        "n": _base64_number(numbers.n),
        "e": _base64_number(numbers.e),
    }
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return private, public


class _Reply:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        return self._body


class _FakeOAuthProviders:
    """Google, GitHub and Microsoft as saml2_auth.views.requests sees them."""

    RequestException = requests.RequestException

    def __init__(self, private_key: bytes, email: str) -> None:
        self._private_key = private_key
        self.email = email
        self.nonce: str | None = None

    def _sign(self, claims: dict[str, Any]) -> str:
        return jwt.encode(
            claims, self._private_key, algorithm="RS256", headers={"kid": _KID}
        )

    def _google_tokens(self) -> dict[str, str]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": "https://accounts.google.com",
            "aud": _GOOGLE_CLIENT,
            "sub": "synthetic-google-issuer-subject",
            "email": self.email,
            "email_verified": True,
            "name": "Synthetic Google",
            "iat": now,
            "exp": now + 300,
        }
        return {"access_token": _ACCESS_TOKEN, "id_token": self._sign(claims)}

    def _microsoft_tokens(self) -> dict[str, str]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": f"https://login.microsoftonline.com/{_DIRECTORY}/v2.0",
            "aud": _MICROSOFT_CLIENT,
            "sub": "synthetic-microsoft-issuer-subject",
            "tid": _DIRECTORY,
            "oid": _OBJECT_ID,
            "email": self.email,
            "preferred_username": self.email,
            "xms_edov": True,
            "name": "Synthetic Microsoft",
            "iat": now,
            "nbf": now,
            "exp": now + 300,
        }
        if self.nonce is not None:
            claims["nonce"] = self.nonce
        return {"access_token": _ACCESS_TOKEN, "id_token": self._sign(claims)}

    def post(self, url: str, **_kwargs: Any) -> _Reply:
        host = urlparse(url).hostname
        if host == _GOOGLE_HOST:
            return _Reply(200, self._google_tokens())
        if host == _GITHUB_HOST:
            return _Reply(200, {"access_token": _ACCESS_TOKEN})
        if host == _MICROSOFT_HOST:
            return _Reply(200, self._microsoft_tokens())
        return _Reply(404, {})

    def get(self, url: str, **_kwargs: Any) -> _Reply:
        if url == f"{_GITHUB_API}/user":
            import zlib

            return _Reply(
                200,
                {
                    "id": zlib.crc32(self.email.encode()) + 1,
                    "email": self.email,
                    "name": "Synthetic GitHub",
                    "login": "synthetic",
                },
            )
        if url == f"{_GITHUB_API}/user/emails":
            return _Reply(
                200,
                [{"email": self.email, "primary": True, "verified": True}],
            )
        return _Reply(404, {})


def _access_row(user: Any, **fields: Any) -> AuthToken:
    values: dict[str, Any] = {
        "user": user,
        "auth_type": AuthTokenType.ACCESS.value,
        "is_active": True,
        "last_used_at": timezone.now(),
        **fields,
    }
    return AuthToken.objects.create(**values)


def _bearer(user: Any, row: AuthToken) -> str:
    """The token naming ``row`` as a sign-in, and as a reset link was before
    links carried a purpose: the same two ids."""
    payload: dict[str, str] = {"user_id": str(user.id), "id": str(row.id)}
    return generate_encrypted_message(payload)


def _password_sign_in(api_client: Any, user: Any) -> dict[str, Any]:
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": PASSWORD},
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _refresh_exchange(api_client: Any, refresh: str) -> str:
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        response = api_client.post(
            "/accounts/token/refresh/", {"refresh": refresh}, format="json"
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    return str(response.json()["access"])


def _oauth_callback_sign_in(
    provider: str,
    api_client: Any,
    user: Any,
    oauth_signing_key: tuple[bytes, dict[str, str]],
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    private, public = oauth_signing_key
    fake = _FakeOAuthProviders(private, user.email)
    monkeypatch.setattr(saml_views, "requests", fake)
    monkeypatch.setattr(saml_views, "AUTH0_DOMAIN", _GOOGLE_HOST)
    monkeypatch.setattr(saml_views, "AUTH0_CLIENT_ID", _GOOGLE_CLIENT)
    monkeypatch.setattr(
        saml_views, "GOOGLE_USERINFO_API", "https://userinfo.issuer-test.invalid"
    )
    monkeypatch.setattr(saml_views, "GITHUB_OAUTH_URL", f"https://{_GITHUB_HOST}")
    monkeypatch.setattr(saml_views, "GITHUB_API_ENDPOINT", _GITHUB_API)
    monkeypatch.setattr(saml_views, "MICROSOFT_OAUTH_URL", f"https://{_MICROSOFT_HOST}")
    monkeypatch.setattr(saml_views, "MICROSOFT_CLIENT_ID", _MICROSOFT_CLIENT)
    monkeypatch.setattr(
        saml_views, "MICROSOFT_GRAPH_API", "https://graph.issuer-test.invalid"
    )
    settings.GOOGLE_OAUTH_JWKS_URL = _GOOGLE_KEYS_URL
    settings.MICROSOFT_OAUTH_JWKS_URL = _MICROSOFT_KEYS_URL
    cache.clear()
    for prefix, url in (
        ("google-oauth-jwks:", _GOOGLE_KEYS_URL),
        ("microsoft-oauth-jwks:", _MICROSOFT_KEYS_URL),
    ):
        cache.set(prefix + hashlib.sha256(url.encode()).hexdigest(), [public], 3600)
    try:
        with (
            patch("saml2_auth.views.track_mixpanel_event"),
            patch("accounts.utils.process_post_registration"),
            patch("accounts.utils.track_mixpanel_event"),
            patch("accounts.utils.mixpanel_tracker"),
        ):
            query = start_oauth_login(api_client, provider)
            if provider == "microsoft":
                fake.nonce = query["nonce"]
            response = api_client.get(
                reverse(_OAUTH_CALLBACKS[provider]),
                {"code": _CODE, "state": query["state"]},
            )
            return _redeem_sso_redirect(api_client, response, kind=KIND_SSO)
    finally:
        cache.clear()


def _redeem_sso_redirect(api_client: Any, response: Any, *, kind: str) -> str:
    assert response.status_code == status.HTTP_302_FOUND, response.content
    parsed_redirect = urlparse(response["Location"])
    redirect_query = parse_qs(parsed_redirect.query)
    redirect_fragment = parse_qs(parsed_redirect.fragment)
    assert "sso_code" not in redirect_query, redirect_query
    assert "sso_token" not in redirect_query, redirect_query
    assert "denied" not in redirect_query, redirect_query
    assert "denied" not in redirect_fragment, redirect_fragment
    assert "sso_token" not in redirect_fragment, redirect_fragment
    codes = redirect_fragment.get("sso_code", [])
    assert len(codes) == 1, redirect_fragment
    origin = _app_origin()
    ctx = (
        nullcontext()
        if origin
        else override_settings(APP_BASE_URL="http://localhost:3000")
    )
    effective_origin = origin or "http://localhost:3000"
    with ctx:
        redeem_response = api_client.post(
            reverse("handoff-redeem"),
            {"code": codes[0], "kind": kind},
            format="json",
            HTTP_ORIGIN=effective_origin,
        )
    assert redeem_response.status_code == status.HTTP_200_OK, redeem_response.content
    return str(redeem_response.data["access"])


def _saml_callback_sign_in(
    api_client: Any,
    user: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=user.organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    keypair = create_idp_keypair(tmp_path, "idp-issuer-signin")
    metadata = build_idp_metadata(keypair, "okta")
    SAMLMetadataModel.no_workspace_objects.create(
        organization=user.organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"issuer-signin-relay-{uuid4().hex}",
        is_enabled=True,
        meta=metadata,
    )
    monkeypatch.setattr(saml_views, "_saml_sso_entitled", lambda: True)
    monkeypatch.setattr(saml_views, "BASE_DIR", str(tmp_path))

    attempt = bound_attempt(api_client, email=user.email)
    payload = signed_response(
        keypair,
        request_id=attempt.request_id,
        recipient=get_assertion_url,
        destination=get_assertion_url,
        audience=get_entity_id,
        subject_email=user.email,
    )
    candidate_key = post_acs(api_client, attempt.relay, payload)
    response = complete(api_client, candidate_key)

    return _redeem_sso_redirect(api_client, response, kind=KIND_SAML)


def _issued_access(
    issuer: str,
    api_client: Any,
    user: Any,
    *,
    oauth_signing_key: tuple[bytes, dict[str, str]],
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> str:
    """The access token each real issuer hands out."""
    if issuer == "password_sign_in":
        return str(_password_sign_in(api_client, user)["access"])
    if issuer == "issue_tokens":
        # Second factor, passkey and self-hosted signup all end here.
        from accounts.services.token_service import issue_tokens

        return str(issue_tokens(user)["access"])
    if issuer == "support_session":
        from accounts.services.sos_service import start_sos_session

        return str(start_sos_session(user, source="test")["access"])
    if issuer == "refresh_exchange":
        return _refresh_exchange(
            api_client, str(_password_sign_in(api_client, user)["refresh"])
        )
    if issuer in _OAUTH_CALLBACKS:
        return _oauth_callback_sign_in(
            issuer, api_client, user, oauth_signing_key, settings, monkeypatch
        )
    if issuer == "saml":
        return _saml_callback_sign_in(api_client, user, tmp_path, monkeypatch)
    raise AssertionError(issuer)


ISSUERS: list[str] = [
    "password_sign_in",
    "issue_tokens",
    "support_session",
    "refresh_exchange",
    "google",
    "github",
    "microsoft",
    "saml",
]


@pytest.mark.integration
@pytest.mark.django_db
class TestEveryIssuerStillSignsIn:
    @pytest.mark.parametrize("issuer", ISSUERS)
    def test_the_issued_access_token_signs_in(
        self,
        issuer: str,
        api_client: Any,
        user: Any,
        oauth_signing_key: tuple[bytes, dict[str, str]],
        settings: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        token: str = _issued_access(
            issuer,
            api_client,
            user,
            oauth_signing_key=oauth_signing_key,
            settings=settings,
            monkeypatch=monkeypatch,
            tmp_path=tmp_path,
        )

        signed_in, _token, scope = decode_token(token)

        assert signed_in.pk == user.pk
        if issuer == "saml":
            assert scope is not None
            assert AuthToken.objects.filter(
                user=user,
                auth_origin=AuthTokenOrigin.SAML,
                scoped_organization=user.organization,
                is_active=True,
            ).exists()
        else:
            assert scope is None

    def test_a_marked_reset_row_does_not(self, user: Any) -> None:
        row = _access_row(user, auth_origin=PASSWORD_RESET_ORIGIN)

        with pytest.raises(AuthenticationFailed):
            decode_token(_bearer(user, row))
