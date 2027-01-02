"""Verify SSO and social sign-in callbacks honour enrolled second factors."""

import json
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.recovery_code import RecoveryCode
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.services.handoff_exchange import binder_cookie_name
from accounts.services.recovery_service import generate_recovery_codes
from accounts.services.token_service import CredentialStateChanged
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.services.two_factor_challenge import (
    ACCOUNT_LIMITS,
    CHALLENGE_TTL,
    _account_key,
    _attempts_key,
    validate_challenge,
)
from accounts.services.two_factor_login import compute_new_org_flag
from accounts.tests.test_webauthn_input import credential_envelope
from saml2_auth import views
from saml2_auth.models import (
    MicrosoftIdentityLink,
    SamlLoginAttempt,
    SAMLMetadataModel,
    SamlResponseCandidate,
)
from saml2_auth.tests.oauth_helpers import start_oauth_login


def _make_user_with_2fa(email: str, *, enable_2fa: bool = True):
    org = Organization.objects.create(name=f"Org-{email}")
    user = User.objects.create_user(
        email=email,
        password="SyntheticPassword123!",
        organization=org,
        is_active=True,
    )
    if enable_2fa:
        UserTOTPDevice.objects.create(
            user=user,
            secret_encrypted="synthetic-secret",
            confirmed=True,
        )
    return org, user


def _assert_2fa_challenge_redirect(
    response, user, *, expected_auth: str
) -> tuple[str, str]:
    """Assert the redirect carries only a bound challenge; return the challenge
    token and the binder the redirect set in the browser."""
    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    query = parse_qs(parsed.query)
    for name in ("challenge_token", "requires_two_factor", "methods", "next", "auth"):
        assert name not in query
    params = parse_qs(parsed.fragment)
    assert "sso_code" not in params
    assert "sso_token" not in params
    assert params.get("requires_two_factor") == ["true"]
    assert params.get("auth") == [expected_auth]
    assert "totp" in (params.get("methods", [""])[0]).split(",")
    challenge_token = params["challenge_token"][0]
    cookie = response.cookies[binder_cookie_name(challenge_token)]
    assert int(cookie["max-age"]) == CHALLENGE_TTL
    assert cookie["path"] == "/"
    assert cookie["httponly"]
    binder = cookie.value
    validated = validate_challenge(challenge_token, binders=(binder,))
    assert validated is not None
    assert str(validated["user_id"]) == str(user.id)
    assert AuthToken.objects.filter(user=user).count() == 0
    return challenge_token, binder


def _assert_deleted(response, name: str, path: str = "/") -> None:
    cookie = response.cookies[name]
    assert int(cookie["max-age"]) == 0
    assert cookie["path"] == path


def _enroll_totp(user) -> pyotp.TOTP:
    _device, _uri, secret = create_totp_device(user)
    totp = pyotp.TOTP(secret)
    setup_time = timezone.now() - timedelta(seconds=30)
    with patch("accounts.services.totp_service.timezone.now", return_value=setup_time):
        assert confirm_totp_device(user, totp.at(setup_time))
    return totp


def _google_callback(client: APIClient, monkeypatch, user):
    state = start_oauth_login(client, "google")["state"]
    token_resp = MagicMock(status_code=200)
    token_resp.json.return_value = {
        "id_token": "synthetic-id-token",
        "access_token": "synthetic-access-token",
    }
    monkeypatch.setattr(views.requests, "post", lambda *a, **kw: token_resp)
    monkeypatch.setattr(
        views,
        "verify_google_id_token",
        lambda *a, **kw: {
            "email": user.email,
            "email_verified": True,
            "name": "Google User",
        },
    )
    monkeypatch.setattr(
        views,
        "resolve_sso_user",
        lambda *a, **kw: (user, views.default_next_url, "false"),
    )
    return client.get(
        reverse("auth0_callback"), {"code": "synthetic-code", "state": state}
    )


def _google_2fa_challenge(monkeypatch, email: str):
    """A Google sign-in of a TOTP user: (client holding the binder, user,
    totp, challenge token, binder)."""
    _, user = _make_user_with_2fa(email, enable_2fa=False)
    totp = _enroll_totp(user)
    # Reload: the instance still caches the device as unconfirmed.
    user = User.objects.get(pk=user.pk)
    client = APIClient()
    response = _google_callback(client, monkeypatch, user)
    token, binder = _assert_2fa_challenge_redirect(
        response, user, expected_auth="google"
    )
    return client, user, totp, token, binder


def _attempt_counters(token: str, user) -> list[object]:
    """The challenge's and the account's attempt counters."""
    keys = [_attempts_key(token)] + [
        _account_key(str(user.id), window) for _, window in ACCOUNT_LIMITS
    ]
    return [cache.get(key) for key in keys]


_PASSKEY_SESSION = "sso-2fa-passkey-session"


def _passkey_verify(client: APIClient, token: str):
    cache.set(
        f"webauthn_auth_challenge:{_PASSKEY_SESSION}",
        json.dumps({"challenge": "dGVzdA"}),
        timeout=120,
    )
    with patch("accounts.views.two_factor_views.verify_authentication"):
        return client.post(
            "/accounts/2fa/verify/passkey/",
            {
                "challenge_token": token,
                "session_id": _PASSKEY_SESSION,
                "credential": credential_envelope(),
            },
            format="json",
        )


@pytest.mark.django_db
class TestSSOTwoFactorEnforcement:
    def setup_method(self):
        cache.clear()

    def test_google_auth0_callback_issues_2fa_challenge_not_access_token(
        self, monkeypatch
    ):
        _, user = _make_user_with_2fa("google-2fa@example.test", enable_2fa=True)
        client = APIClient()
        state = start_oauth_login(client, "google")["state"]

        token_resp = MagicMock(status_code=200)
        token_resp.json.return_value = {
            "id_token": "synthetic-id-token",
            "access_token": "synthetic-access-token",
        }
        monkeypatch.setattr(views.requests, "post", lambda *a, **kw: token_resp)
        monkeypatch.setattr(
            views,
            "verify_google_id_token",
            lambda *a, **kw: {
                "email": user.email,
                "email_verified": True,
                "name": "Google User",
            },
        )
        monkeypatch.setattr(
            views,
            "resolve_sso_user",
            lambda *a, **kw: (user, views.default_next_url, "false"),
        )

        response = client.get(
            reverse("auth0_callback"), {"code": "synthetic-code", "state": state}
        )
        _assert_2fa_challenge_redirect(response, user, expected_auth="google")

    def test_google_auth0_callback_without_2fa_issues_sso_code(self, monkeypatch):
        _, user = _make_user_with_2fa("google-no2fa@example.test", enable_2fa=False)
        client = APIClient()
        state = start_oauth_login(client, "google")["state"]

        token_resp = MagicMock(status_code=200)
        token_resp.json.return_value = {
            "id_token": "synthetic-id-token",
            "access_token": "synthetic-access-token",
        }
        monkeypatch.setattr(views.requests, "post", lambda *a, **kw: token_resp)
        monkeypatch.setattr(
            views,
            "verify_google_id_token",
            lambda *a, **kw: {
                "email": user.email,
                "email_verified": True,
                "name": "Google Plain",
            },
        )
        monkeypatch.setattr(
            views,
            "resolve_sso_user",
            lambda *a, **kw: (user, views.default_next_url, "false"),
        )

        response = client.get(
            reverse("auth0_callback"), {"code": "synthetic-code", "state": state}
        )
        assert response.status_code == 302
        parsed_location = urlparse(response["Location"])
        assert "sso_code" not in parse_qs(parsed_location.query)
        params = parse_qs(parsed_location.fragment)
        assert "sso_code" in params
        assert "sso_token" not in params
        assert "challenge_token" not in params
        assert AuthToken.objects.filter(user=user).count() == 1

    def test_github_callback_issues_2fa_challenge_not_access_token(self, monkeypatch):
        _, user = _make_user_with_2fa("github-2fa@example.test", enable_2fa=True)
        client = APIClient()
        state = start_oauth_login(client, "github")["state"]

        token_resp = MagicMock(status_code=200)
        token_resp.json.return_value = {"access_token": "synthetic-gh-token"}
        user_resp = MagicMock(status_code=200)
        user_resp.json.return_value = {
            "id": 424242,
            "name": "GH User",
            "login": "ghuser",
        }
        emails_resp = MagicMock(status_code=200)
        emails_resp.json.return_value = [
            {"email": user.email, "primary": True, "verified": True}
        ]

        monkeypatch.setattr(views.requests, "post", lambda *a, **kw: token_resp)

        def fake_get(url, *args, **kwargs):
            return emails_resp if url.endswith("/emails") else user_resp

        monkeypatch.setattr(views.requests, "get", fake_get)
        monkeypatch.setattr(
            views,
            "resolve_sso_user",
            lambda *a, **kw: (user, views.default_next_url, "false"),
        )

        response = client.get(
            reverse("github-callback"), {"code": "synthetic-code", "state": state}
        )
        _assert_2fa_challenge_redirect(response, user, expected_auth="github")

    def test_microsoft_callback_issues_2fa_challenge_not_access_token(
        self, monkeypatch
    ):
        _, user = _make_user_with_2fa("ms-2fa@example.test", enable_2fa=True)
        client = APIClient()
        state = start_oauth_login(client, "microsoft")["state"]
        MicrosoftIdentityLink.objects.create(
            user=user, tenant_id="tenant-1", object_id="oid-1"
        )

        token_resp = MagicMock(status_code=200)
        token_resp.json.return_value = {
            "id_token": "synthetic-ms-id",
            "access_token": "synthetic-ms-access",
        }
        profile_resp = MagicMock(status_code=200)
        profile_resp.json.return_value = {
            "mail": user.email,
            "displayName": "MS User",
        }
        monkeypatch.setattr(views.requests, "post", lambda *a, **kw: token_resp)
        monkeypatch.setattr(views.requests, "get", lambda *a, **kw: profile_resp)
        monkeypatch.setattr(
            views,
            "verify_microsoft_id_token",
            lambda *a, **kw: {
                "tid": "tenant-1",
                "oid": "oid-1",
                "email": user.email,
                "name": "MS User",
            },
        )

        response = client.get(
            reverse("microsoft-callback"), {"code": "synthetic-code", "state": state}
        )
        _assert_2fa_challenge_redirect(response, user, expected_auth="microsoft")

    def test_saml_complete_issues_2fa_challenge_not_access_token(
        self, monkeypatch, settings
    ):
        import hashlib

        settings.SAML_LOGIN_ENABLED = True
        org, user = _make_user_with_2fa("saml-2fa@example.test", enable_2fa=True)
        meta = "<EntityDescriptor/>"
        meta_sha256 = hashlib.sha256(meta.encode()).hexdigest()
        idp = SAMLMetadataModel.objects.create(
            organization=org,
            identity_type=SAMLMetadataModel.IDENTITY_AWS,
            relay_state="relay-state-2fa-test",
            meta=meta,
            is_enabled=True,
            deleted=False,
        )
        expires_at = datetime.now(UTC) + timedelta(minutes=5)
        attempt = SamlLoginAttempt.objects.create(
            relay_key="relay-1",
            request_id="req-1",
            idp=idp,
            organization=org,
            binder_hash="0" * 64,
            next_path="/dashboard/",
            expires_at=expires_at,
            idp_meta_sha256=meta_sha256,
            idp_generation=idp.security_generation,
        )
        candidate = SamlResponseCandidate.objects.create(
            candidate_key="cand-1",
            attempt=attempt,
            payload=b"<Response/>",
            payload_bytes=len(b"<Response/>"),
            expires_at=expires_at,
        )
        fake_parsed = MagicMock()
        fake_parsed.get_subject.return_value = SimpleNamespace(text=user.email)
        fake_parsed.get_identity.return_value = {"email": [user.email]}
        fake_sp = MagicMock()
        fake_sp.parse_authn_request_response.return_value = fake_parsed
        facts = SimpleNamespace(not_on_or_after=expires_at)

        monkeypatch.setattr(
            views,
            "claim_attempt",
            lambda *a, **kw: (attempt, b"<Response/>"),
        )
        monkeypatch.setattr(views, "build_sp_client", lambda *a, **kw: fake_sp)
        monkeypatch.setattr(views, "verify_assertion_bindings", lambda *a, **kw: facts)
        monkeypatch.setattr(views, "resolve_assertion_user", lambda *a, **kw: user)
        monkeypatch.setattr(views, "require_active_membership", lambda *a, **kw: None)
        issue_mock = MagicMock(return_value="should-not-be-minted")
        monkeypatch.setattr(views, "issue_token", issue_mock)

        from saml2_auth.oauth_state import saml_binder_cookie_name

        client = APIClient()
        client.cookies[saml_binder_cookie_name(attempt.id)] = "binder-1"
        response = client.get(reverse("complete"), {"c": candidate.candidate_key})

        issue_mock.assert_not_called()
        _assert_2fa_challenge_redirect(response, user, expected_auth="saml")


def test_url_with_fragment_params_merges_existing_fragment_and_keeps_query():
    url = views._url_with_fragment_params(
        "https://app.example.test/dashboard?tab=1#keep=yes",
        {"challenge_token": "tok", "next": "/a b"},
    )
    parsed = urlparse(url)
    assert parse_qs(parsed.query) == {"tab": ["1"]}
    assert parse_qs(parsed.fragment) == {
        "keep": ["yes"],
        "challenge_token": ["tok"],
        "next": ["/a b"],
    }


@pytest.mark.django_db
class TestSSOTwoFactorBrowserBinding:
    def setup_method(self):
        cache.clear()

    def test_google_2fa_totp_with_binder_mints_regular_session(self, monkeypatch):
        client, user, totp, token, _ = _google_2fa_challenge(
            monkeypatch, "bind-ok@example.test"
        )
        response = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": token, "code": totp.now()},
            format="json",
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["access"] and body["refresh"]
        assert body["new_org"] is compute_new_org_flag(user)
        assert AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.ACCESS.value, is_active=True
        ).exists()
        assert not AuthToken.objects.filter(
            user=user, auth_origin=AuthTokenOrigin.SAML
        ).exists()
        _assert_deleted(response, binder_cookie_name(token))
        assert "fi_refresh" not in response.cookies

    @pytest.mark.parametrize("presented", [None, "wrong"])
    def test_verify_refuses_missing_or_wrong_binder_without_spending(
        self, monkeypatch, presented
    ):
        _, user, totp, token, _ = _google_2fa_challenge(
            monkeypatch, f"bind-{presented}@example.test"
        )
        counters = _attempt_counters(token, user)
        other = APIClient()
        if presented:
            other.cookies[binder_cookie_name(token)] = secrets.token_urlsafe(32)
        response = other.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": token, "code": totp.now()},
            format="json",
        )
        assert response.status_code == 400
        assert "Invalid or expired verification session." in response.content.decode()
        assert AuthToken.objects.filter(user=user).count() == 0
        assert _attempt_counters(token, user) == counters
        assert binder_cookie_name(token) not in response.cookies

    def test_recovery_and_passkey_verify_refuse_missing_binder(self, monkeypatch):
        _, user, _, token, _ = _google_2fa_challenge(
            monkeypatch, "bind-rec@example.test"
        )
        code = generate_recovery_codes(user)[0]
        counters = _attempt_counters(token, user)
        other = APIClient()
        recovery = other.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": token, "code": code},
            format="json",
        )
        assert recovery.status_code == 400
        assert not RecoveryCode.objects.filter(user=user, is_used=True).exists()
        passkey = _passkey_verify(other, token)
        assert passkey.status_code == 400
        assert "Invalid or expired verification session." in passkey.content.decode()
        assert AuthToken.objects.filter(user=user).count() == 0
        assert _attempt_counters(token, user) == counters

    def test_passkey_options_needs_no_binder(self, monkeypatch):
        _, _, _, token, _ = _google_2fa_challenge(monkeypatch, "bind-opts@example.test")
        response = APIClient().post(
            "/accounts/2fa/verify/passkey/options/",
            {"challenge_token": token},
            format="json",
        )
        assert response.status_code == 200, response.content

    def test_recovery_success_deletes_binder(self, monkeypatch):
        client, user, _, token, _ = _google_2fa_challenge(
            monkeypatch, "bind-rec-ok@example.test"
        )
        code = generate_recovery_codes(user)[0]
        response = client.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": token, "code": code},
            format="json",
        )
        assert response.status_code == 200, response.content
        _assert_deleted(response, binder_cookie_name(token))

    def test_passkey_success_deletes_binder(self, monkeypatch):
        client, _, _, token, _ = _google_2fa_challenge(
            monkeypatch, "bind-pk-ok@example.test"
        )
        response = _passkey_verify(client, token)
        assert response.status_code == 200, response.content
        _assert_deleted(response, binder_cookie_name(token))

    def test_recovery_credential_change_deletes_binder(self, monkeypatch):
        client, user, _, token, _ = _google_2fa_challenge(
            monkeypatch, "bind-rec-cred@example.test"
        )
        code = generate_recovery_codes(user)[0]
        with patch(
            "accounts.services.two_factor_login.issue_tokens",
            side_effect=CredentialStateChanged,
        ):
            response = client.post(
                "/accounts/2fa/verify/recovery/",
                {"challenge_token": token, "code": code},
                format="json",
            )
        assert response.status_code == 400
        _assert_deleted(response, binder_cookie_name(token))

    def test_wrong_code_keeps_binder(self, monkeypatch):
        client, _, _, token, _ = _google_2fa_challenge(
            monkeypatch, "bind-wrong-code@example.test"
        )
        response = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": token, "code": "000000"},
            format="json",
        )
        assert response.status_code == 400
        assert binder_cookie_name(token) not in response.cookies
        assert validate_challenge(token, count_attempt=False, check_binding=False)


@pytest.mark.parametrize(
    "saml",
    [
        "not-a-dict",
        {"attempt_id": 123, "not_on_or_after": None},
        {"attempt_id": "a1", "not_on_or_after": "soon"},
    ],
)
def test_malformed_saml_challenge_record_is_refused_and_deleted(saml):
    cache.clear()
    challenge_id = "11111111-1111-4111-8111-111111111111"
    key = f"2fa_challenge:{challenge_id}"
    cache.set(
        key,
        json.dumps(
            {
                "user_id": "u-1",
                "email": "",
                "methods": ["totp"],
                "attempts": 0,
                "created_at": 0,
                "saml": saml,
            }
        ),
        timeout=60,
    )
    with patch(
        "accounts.services.two_factor_challenge.log_challenge_outcome"
    ) as log_outcome:
        assert validate_challenge(challenge_id, check_binding=False) is None
    assert cache.get(key) is None
    log_outcome.assert_called_once_with("expired", "u-1")
