"""Tests for linking GitHub OAuth sign-in by stable GitHub user id."""

from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from saml2_auth import views
from saml2_auth.models import GitHubIdentityLink
from saml2_auth.tests.test_oauth_callback_state import start_oauth_login


def _stub_github_http(
    monkeypatch,
    *,
    user_payload,
    emails_payload=None,
):
    token_resp = MagicMock(status_code=200)
    token_resp.json.return_value = {"access_token": "synthetic-gh-access-token"}
    monkeypatch.setattr(views.requests, "post", lambda *a, **kw: token_resp)

    def fake_get(url, *a, **kw):
        resp = MagicMock(status_code=200)
        if url.endswith("/user/emails"):
            resp.json.return_value = (
                emails_payload if emails_payload is not None else []
            )
        else:
            resp.json.return_value = user_payload
        return resp

    monkeypatch.setattr(views.requests, "get", fake_get)


def _complete_github_callback(client: APIClient):
    state = start_oauth_login(client, "github")["state"]
    return client.get(
        reverse("github-callback"), {"code": "synthetic-code", "state": state}
    )


@pytest.mark.django_db
class TestGitHubIdentityLink:
    def test_first_github_signin_links_user_by_github_id(self, monkeypatch, user):
        _stub_github_http(
            monkeypatch,
            user_payload={"id": 10042, "name": "Dev User", "login": "devuser"},
            emails_payload=[{"email": user.email, "primary": True, "verified": True}],
        )

        client = APIClient()
        response = _complete_github_callback(client)

        assert response.status_code == 302
        fragment = parse_qs(urlparse(response["Location"]).fragment)
        assert "sso_code" in fragment
        link = GitHubIdentityLink.objects.get(github_user_id="10042")
        assert link.user_id == user.id

    def test_linked_github_user_resolves_by_id_even_after_email_change(
        self, monkeypatch, user
    ):
        GitHubIdentityLink.objects.create(user=user, github_user_id="20099")
        other_user = User.objects.create_user(
            email="other-github@example.test",
            password="StrongPassword!123",
            is_active=True,
        )

        # Even if GitHub now reports another user's email, the linked id wins
        # and signs in as the linked user without calling /user/emails.
        _stub_github_http(
            monkeypatch,
            user_payload={
                "id": 20099,
                "name": "Renamed User",
                "login": "renamed",
                "email": other_user.email,
            },
            emails_payload=[
                {"email": other_user.email, "primary": True, "verified": True}
            ],
        )

        client = APIClient()
        response = _complete_github_callback(client)

        assert response.status_code == 302
        fragment = parse_qs(urlparse(response["Location"]).fragment)
        assert "sso_code" in fragment
        assert GitHubIdentityLink.objects.filter(user=other_user).count() == 0
        assert GitHubIdentityLink.objects.get(github_user_id="20099").user_id == user.id

    def test_different_github_id_cannot_take_over_already_linked_account(
        self, monkeypatch, user
    ):
        GitHubIdentityLink.objects.create(user=user, github_user_id="30001")
        _stub_github_http(
            monkeypatch,
            user_payload={"id": 39999, "name": "Other GH", "login": "othergh"},
            emails_payload=[{"email": user.email, "primary": True, "verified": True}],
        )

        client = APIClient()
        response = _complete_github_callback(client)

        assert response.status_code == 302
        parsed = urlparse(response["Location"])
        query = parse_qs(parsed.query)
        assert query.get("denied") == ["true"]
        assert "reason" in query
        assert "sso_code" not in parse_qs(parsed.fragment)
        assert not GitHubIdentityLink.objects.filter(github_user_id="39999").exists()

    @pytest.mark.parametrize("bad_id", [None, "", "12345", 0, -5, True])
    def test_missing_or_invalid_github_user_id_is_refused(
        self, monkeypatch, user, bad_id
    ):
        payload = {"name": "Bad ID", "login": "badid"}
        if bad_id is not None:
            payload["id"] = bad_id
        _stub_github_http(
            monkeypatch,
            user_payload=payload,
            emails_payload=[{"email": user.email, "primary": True, "verified": True}],
        )

        client = APIClient()
        response = _complete_github_callback(client)

        assert response.status_code == 302
        parsed = urlparse(response["Location"])
        query = parse_qs(parsed.query)
        assert query.get("denied") == ["true"]
        assert "reason" in query
        assert "sso_code" not in parse_qs(parsed.fragment)
        assert not GitHubIdentityLink.objects.exists()

    def test_inactive_linked_user_is_denied(self, monkeypatch, user):
        user.is_active = False
        user.save(update_fields=["is_active"])
        GitHubIdentityLink.objects.create(user=user, github_user_id="40010")
        _stub_github_http(
            monkeypatch,
            user_payload={"id": 40010, "name": "Inactive", "login": "inactive"},
        )

        client = APIClient()
        response = _complete_github_callback(client)

        assert response.status_code == 302
        parsed = urlparse(response["Location"])
        query = parse_qs(parsed.query)
        assert query.get("denied") == ["true"]
        assert query.get("reason_code") == ["account_inactive"]
        assert "sso_code" not in parse_qs(parsed.fragment)
