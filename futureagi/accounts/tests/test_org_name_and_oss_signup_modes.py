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


@pytest.mark.django_db
def test_deployment_info_exposes_public_signup_open_for_oss_modes(api_client):
    """GET /api/deployment-info/ exposes public_signup_open so login/register UI
    can stay in sync with SIGNUP_MODE / OSS_ALLOW_PUBLIC_SIGNUP."""
    with patch.dict(
        "os.environ",
        {
            "CLOUD_DEPLOYMENT": "",
            "EE_LICENSE_KEY": "",
            "SIGNUP_MODE": "",
            "OSS_ALLOW_PUBLIC_SIGNUP": "",
        },
        clear=False,
    ):
        resp_closed = api_client.get("/api/deployment-info/")
    assert resp_closed.status_code == status.HTTP_200_OK, resp_closed.content
    assert resp_closed.json()["result"]["public_signup_open"] is False

    with patch.dict(
        "os.environ",
        {
            "CLOUD_DEPLOYMENT": "",
            "EE_LICENSE_KEY": "",
            "SIGNUP_MODE": "open",
            "OSS_ALLOW_PUBLIC_SIGNUP": "",
        },
        clear=False,
    ):
        resp_open = api_client.get("/api/deployment-info/")
    assert resp_open.status_code == status.HTTP_200_OK, resp_open.content
    assert resp_open.json()["result"]["public_signup_open"] is True

    with patch.dict(
        "os.environ",
        {
            "CLOUD_DEPLOYMENT": "",
            "EE_LICENSE_KEY": "",
            "SIGNUP_MODE": "",
            "OSS_ALLOW_PUBLIC_SIGNUP": "true",
        },
        clear=False,
    ):
        resp_legacy = api_client.get("/api/deployment-info/")
    assert resp_legacy.status_code == status.HTTP_200_OK, resp_legacy.content
    assert resp_legacy.json()["result"]["public_signup_open"] is True


@pytest.mark.django_db
def test_oss_open_signup_enforces_per_ip_daily_rate_cap(api_client, user, settings):
    """Real OSS IP-cap test: when SIGNUP_MODE=open outside ENV_TYPE=local/test,
    repeated public-IP sign-ups hit SIGNUP_MAX_PER_IP_PER_DAY with 403
    SIGNUP_IP_RATE_LIMITED."""
    from django.core.cache import caches

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "oss-signup-ip-cap-test",
        }
    }
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 2
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 10
    settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY = 10
    caches["default"].clear()

    public_ip = "198.51.100.77"
    with (
        patch("accounts.views.signup.is_oss", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "production", "SIGNUP_MODE": "open"},
            clear=False,
        ),
    ):
        r1 = api_client.post(
            "/accounts/signup/",
            {
                "email": "ipcap1@alpha-org.test",
                "full_name": "Cap One",
                "company_name": "Alpha Org",
                "password": "StrongPassword!2026",
                "recaptcha_response": "",
            },
            format="json",
            REMOTE_ADDR=public_ip,
        )
        r2 = api_client.post(
            "/accounts/signup/",
            {
                "email": "ipcap2@beta-org.test",
                "full_name": "Cap Two",
                "company_name": "Beta Org",
                "password": "StrongPassword!2026",
                "recaptcha_response": "",
            },
            format="json",
            REMOTE_ADDR=public_ip,
        )
        r3 = api_client.post(
            "/accounts/signup/",
            {
                "email": "ipcap3@gamma-org.test",
                "full_name": "Cap Three",
                "company_name": "Gamma Org",
                "password": "StrongPassword!2026",
                "recaptcha_response": "",
            },
            format="json",
            REMOTE_ADDR=public_ip,
        )

    assert r1.status_code == status.HTTP_200_OK, r1.content
    assert r2.status_code == status.HTTP_200_OK, r2.content
    assert r3.status_code == status.HTTP_403_FORBIDDEN, r3.content
    assert r3.json()["result"]["error_code"] == "SIGNUP_IP_RATE_LIMITED"
    assert User.objects.filter(email="ipcap1@alpha-org.test").exists()
    assert User.objects.filter(email="ipcap2@beta-org.test").exists()
    assert not User.objects.filter(email="ipcap3@gamma-org.test").exists()
