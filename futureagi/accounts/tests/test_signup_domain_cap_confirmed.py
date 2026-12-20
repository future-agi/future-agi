"""Regression tests ensuring unconfirmed signups do not exhaust the per-domain signup cap."""

import os
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from accounts.models import User
from accounts.views.signup import (
    account_activation_token,
    record_confirmed_signup_domain,
)

DOMAIN = "acme-domain-cap.example"
SIGNUP_URL = "/accounts/signup/"
IPS = [
    "198.51.100.10",
    "198.51.100.11",
    "198.51.100.12",
    "198.51.100.13",
    "198.51.100.14",
    "198.51.100.15",
    "198.51.100.16",
]


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def signup_env(settings):
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 3
    settings.SIGNUP_VERIFIED_MAX_PER_IP_PER_DAY = 3
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 5
    settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY = 50
    with (
        patch.dict(os.environ, {"ENV_TYPE": "test", "ALLOW_ANY_EMAIL": "true"}),
        patch("accounts.views.signup._signup_rate_limit_enabled", return_value=True),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.RECAPTCHA_ENABLED", False),
        patch("accounts.views.signup.email_helper"),
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
    ):
        yield


def _signup(api_client, email, ip):
    return api_client.post(
        SIGNUP_URL,
        {
            "email": email,
            "full_name": "Test User",
            "company_name": "Acme",
            "recaptcha_token": "tok",
        },
        format="json",
        REMOTE_ADDR=ip,
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("signup_env")
def test_five_unconfirmed_signups_do_not_block_sixth(api_client):
    for i in range(5):
        resp = _signup(api_client, f"unverified{i}@{DOMAIN}", ip=IPS[i])
        assert resp.status_code == status.HTTP_200_OK

    sixth = _signup(api_client, f"real-user@{DOMAIN}", ip=IPS[5])
    assert sixth.status_code == status.HTTP_200_OK
    assert User.objects.filter(email=f"real-user@{DOMAIN}").exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("signup_env")
def test_five_confirmed_signups_block_sixth(api_client):
    for i in range(5):
        email = f"verified{i}@{DOMAIN}"
        resp = _signup(api_client, email, ip=IPS[i])
        assert resp.status_code == status.HTTP_200_OK
        user = User.objects.get(email=email)
        record_confirmed_signup_domain(user)

    sixth = _signup(api_client, f"sixth@{DOMAIN}", ip=IPS[5])
    assert sixth.status_code == status.HTTP_403_FORBIDDEN
    assert sixth.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
    assert not User.objects.filter(email=f"sixth@{DOMAIN}").exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("signup_env")
def test_five_activated_accounts_block_sixth_signup(api_client):
    for i in range(5):
        user = User.objects.create_user(
            email=f"act{i}@{DOMAIN}",
            password="testpassword123",
            is_active=False,
        )
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        token = account_activation_token.make_token(user)
        act = api_client.get(
            f"/accounts/activate/{uidb64}/{token}/",
            REMOTE_ADDR=IPS[i],
        )
        assert act.status_code == status.HTTP_200_OK

    sixth = _signup(api_client, f"sixth-after-act@{DOMAIN}", ip=IPS[5])
    assert sixth.status_code == status.HTTP_403_FORBIDDEN
    assert sixth.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"


@pytest.mark.django_db
@pytest.mark.usefixtures("signup_env")
@override_settings(SIGNUP_MAX_PER_IP_PER_DAY=1, SIGNUP_VERIFIED_MAX_PER_IP_PER_DAY=1)
def test_ip_cap_still_applies_at_signup_time(api_client):
    first = _signup(api_client, f"ip1@{DOMAIN}", ip=IPS[0])
    second = _signup(api_client, f"ip2@{DOMAIN}", ip=IPS[0])
    assert first.status_code == status.HTTP_200_OK
    assert second.status_code == status.HTTP_403_FORBIDDEN
    assert second.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
