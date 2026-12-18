"""Verify SSO and social sign-in callbacks honour enrolled second factors."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.services.two_factor_challenge import validate_challenge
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


def _assert_2fa_challenge_redirect(response, user, *, expected_auth: str):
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
    validated = validate_challenge(challenge_token)
    assert validated is not None
    assert str(validated["user_id"]) == str(user.id)
    assert AuthToken.objects.filter(user=user).count() == 0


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
        user_resp.json.return_value = {"name": "GH User", "login": "ghuser"}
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
