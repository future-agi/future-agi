"""Which login requests skip reCAPTCHA.

Only addresses on an exact company domain, and requests to a local install
(Host contains "localhost", never on a hosted region), skip it. Every skip is
logged with its reason and nothing else.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import User

PASSWORD = "testpassword123"


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


def _account(organization, email):
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create_user(
        email=email,
        password=PASSWORD,
        name="Exemption Check",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )


def _login(api_client, email, host="app.example.com"):
    return api_client.post(
        "/accounts/token/",
        {"email": email, "password": PASSWORD, "recaptcha_response": "token"},
        format="json",
        HTTP_HOST=host,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "email",
    [
        "member@futureagi-mail.example",
        "member@getfutureagi.example",
        "futureagi.member@gmail.com",
        "oodles.member@example.com",
        "member@sub.futureagi.com",
        "member@futureagi.com.example",
    ],
)
def test_lookalike_addresses_are_verified(api_client, organization, settings, email):
    settings.CLOUD_DEPLOYMENT = "US"
    _account(organization, email)
    with patch("accounts.views.user.verify_recaptcha", return_value=False) as verify:
        response = _login(api_client, email)

    verify.assert_called_once()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["result"]["error_code"] == "LOGIN_RECAPTCHA_FAILED"


@pytest.mark.integration
@pytest.mark.api
def test_company_domain_skips_and_logs_only_the_reason(
    api_client, organization, settings
):
    settings.CLOUD_DEPLOYMENT = "US"
    _account(organization, "member@futureagi.com")
    with (
        patch("accounts.views.user.verify_recaptcha") as verify,
        capture_logs() as logs,
    ):
        response = _login(api_client, "Member@FutureAGI.com")

    verify.assert_not_called()
    assert "LOGIN_RECAPTCHA_FAILED" not in response.content.decode()
    skipped = [e for e in logs if e["event"] == "login_recaptcha_skipped"]
    assert skipped == [
        {
            "event": "login_recaptcha_skipped",
            "reason": "company_domain",
            "log_level": "info",
        }
    ]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("region", ["US", "eu", " EU "])
def test_localhost_host_is_verified_on_hosted_regions(
    api_client, organization, settings, region
):
    settings.CLOUD_DEPLOYMENT = region
    _account(organization, "member@example.com")
    with patch("accounts.views.user.verify_recaptcha", return_value=False) as verify:
        response = _login(api_client, "member@example.com", host="localhost:8000")

    verify.assert_called_once()
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("region", ["", "DEV"])
def test_localhost_host_skips_on_local_installs(
    api_client, organization, settings, region
):
    settings.CLOUD_DEPLOYMENT = region
    _account(organization, "member@example.com")
    with (
        patch("accounts.views.user.verify_recaptcha") as verify,
        capture_logs() as logs,
    ):
        response = _login(api_client, "member@example.com", host="localhost:8000")

    verify.assert_not_called()
    assert "LOGIN_RECAPTCHA_FAILED" not in response.content.decode()
    assert [
        e.get("reason") for e in logs if e["event"] == "login_recaptcha_skipped"
    ] == ["local_host"]
