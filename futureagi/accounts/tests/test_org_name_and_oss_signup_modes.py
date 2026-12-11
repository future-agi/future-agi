"""Tests for OSS signup closed-by-default and open-mode response parity."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import User


@pytest.mark.django_db
def test_oss_signup_closed_by_default_and_open_mode_responses_match(api_client, user):
    """Self-hosted OSS returns 403 SIGNUP_CLOSED after first owner unless
    SIGNUP_MODE=open or OSS_ALLOW_PUBLIC_SIGNUP=true; in open mode, known and
    unknown emails receive identical status and body."""
    payload_existing = {
        "email": user.email,
        "full_name": "Existing User",
        "company_name": "Org A",
        "password": "StrongPassword!2026",
        "recaptcha_response": "",
    }
    payload_fresh = {
        "email": "fresh-open-mode@futureagi.test",
        "full_name": "Fresh User",
        "company_name": "Org B",
        "password": "StrongPassword!2026",
        "recaptcha_response": "",
    }

    # Closed by default once any user exists (checked before email lookup)
    with (
        patch("accounts.views.signup.is_oss", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "test", "SIGNUP_MODE": "", "OSS_ALLOW_PUBLIC_SIGNUP": ""},
            clear=False,
        ),
    ):
        closed_known = api_client.post(
            "/accounts/signup/", payload_existing, format="json"
        )
        closed_unknown = api_client.post(
            "/accounts/signup/", payload_fresh, format="json"
        )

    assert closed_known.status_code == status.HTTP_403_FORBIDDEN
    assert closed_unknown.status_code == status.HTTP_403_FORBIDDEN
    assert closed_known.json()["result"]["error_code"] == "SIGNUP_CLOSED"
    assert closed_unknown.json()["result"]["error_code"] == "SIGNUP_CLOSED"

    # Open mode via SIGNUP_MODE=open returns identical 200 status & body
    with (
        patch("accounts.views.signup.is_oss", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "test", "SIGNUP_MODE": "open"},
            clear=False,
        ),
    ):
        open_known = api_client.post(
            "/accounts/signup/", payload_existing, format="json"
        )
        open_unknown = api_client.post(
            "/accounts/signup/", payload_fresh, format="json"
        )

    assert open_known.status_code == status.HTTP_200_OK, open_known.content
    assert open_unknown.status_code == status.HTTP_200_OK, open_unknown.content
    assert open_known.json() == open_unknown.json()
    assert User.objects.filter(email="fresh-open-mode@futureagi.test").exists()
