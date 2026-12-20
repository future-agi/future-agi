"""Regression tests: POST /accounts/logout/ revokes paired refresh token even when omitted."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message, generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens

pytestmark = pytest.mark.django_db


def _make_user() -> User:
    org = Organization.objects.create(name=f"Logout Org {uuid.uuid4().hex[:8]}")
    return User.objects.create_user(
        email=f"logout-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Logout Tester",
        organization=org,
        is_active=True,
    )


def test_access_only_logout_revokes_paired_refresh_token():
    user = _make_user()
    tokens = issue_tokens(user, accept_invites=False)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

    with patch("sockets.membership.revalidate_user_sockets"):
        logout_resp = client.post(reverse("user-logout"), {}, format="json")
    assert logout_resp.status_code == 200

    client.credentials()
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        refresh_resp = client.post(
            reverse("token_refresh"), {"refresh": tokens["refresh"]}, format="json"
        )
    assert refresh_resp.status_code == 400
    assert (
        AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
        ).count()
        == 0
    )


def test_refreshed_access_token_logout_also_revokes_refresh_token():
    user = _make_user()
    tokens = issue_tokens(user, accept_invites=False)
    client = APIClient()

    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        refresh_resp = client.post(
            reverse("token_refresh"), {"refresh": tokens["refresh"]}, format="json"
        )
    assert refresh_resp.status_code == 200
    refreshed_access = refresh_resp.data["access"]

    client.credentials(HTTP_AUTHORIZATION=f"Bearer {refreshed_access}")
    with patch("sockets.membership.revalidate_user_sockets"):
        logout_resp = client.post(reverse("user-logout"), {}, format="json")
    assert logout_resp.status_code == 200

    client.credentials()
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        second_refresh = client.post(
            reverse("token_refresh"), {"refresh": tokens["refresh"]}, format="json"
        )
    assert second_refresh.status_code == 400


def test_sos_logout_ends_the_support_session_without_touching_user_session():
    user = _make_user()
    user_tokens = issue_tokens(user, accept_invites=False)
    sos_session = start_sos_session(user, source="test")
    # A support session is one access token; there is no refresh to retire.
    assert set(sos_session) == {"access"}
    sos_row_id = decrypt_message(sos_session["access"])["id"]

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sos_session['access']}")
    with patch("sockets.membership.revalidate_user_sockets"):
        logout_resp = client.post(reverse("user-logout"), {}, format="json")
    assert logout_resp.status_code == 200
    assert AuthToken.objects.get(id=sos_row_id).is_active is False

    client.credentials()
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        user_refresh = client.post(
            reverse("token_refresh"), {"refresh": user_tokens["refresh"]}, format="json"
        )
    assert user_refresh.status_code == 200


def test_legacy_access_token_without_refresh_id_still_revokes_regular_refresh():
    user = _make_user()
    tokens = issue_tokens(user, accept_invites=False)
    legacy_access_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    legacy_access = generate_encrypted_message(
        {"user_id": str(user.id), "id": str(legacy_access_row.id)}
    )
    cache.set(
        f"access_token_{legacy_access_row.id}",
        {"token": legacy_access, "user": user},
        timeout=300,
    )

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {legacy_access}")
    with patch("sockets.membership.revalidate_user_sockets"):
        logout_resp = client.post(reverse("user-logout"), {}, format="json")
    assert logout_resp.status_code == 200

    client.credentials()
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        refresh_resp = client.post(
            reverse("token_refresh"), {"refresh": tokens["refresh"]}, format="json"
        )
    assert refresh_resp.status_code == 400
