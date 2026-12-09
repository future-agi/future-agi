"""Which login requests skip reCAPTCHA.

No email address skips it. Only a request to a local install (Host contains
"localhost") does, and never on a hosted deployment (CLOUD_DEPLOYMENT set).
A skip is logged with its reason and nothing else. Installs without
reCAPTCHA keys keep working: verification is disabled there and passes.
A refused token on login, refresh or sign-up is logged as a warning, not an
error.
"""

import os
from unittest.mock import MagicMock, patch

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
        name="Verification Check",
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
        "member@futureagi.com",
        "member@futureagi-mail.example",
        "futureagi.member@gmail.com",
        "oodles.member@example.com",
        "member@oodles.io",
    ],
)
def test_no_email_address_skips_verification(api_client, organization, settings, email):
    settings.CLOUD_DEPLOYMENT = "US"
    _account(organization, email)
    with patch("accounts.views.user.verify_recaptcha", return_value=False) as verify:
        response = _login(api_client, email)

    verify.assert_called_once_with("token", action="login")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["result"]["error_code"] == "LOGIN_RECAPTCHA_FAILED"


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("deployment", ["US", "eu", "DEV", "staging"])
def test_localhost_host_is_verified_on_hosted_deployments(
    api_client, organization, settings, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment
    _account(organization, "member@example.com")
    with patch("accounts.views.user.verify_recaptcha", return_value=False) as verify:
        response = _login(api_client, "member@example.com", host="localhost:8000")

    verify.assert_called_once()
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("deployment", ["", "  "])
def test_localhost_host_skips_on_local_installs_and_logs_only_the_reason(
    api_client, organization, settings, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment
    _account(organization, "member@example.com")
    with (
        patch("accounts.views.user.verify_recaptcha") as verify,
        capture_logs() as logs,
    ):
        response = _login(api_client, "member@example.com", host="localhost:8000")

    verify.assert_not_called()
    assert "LOGIN_RECAPTCHA_FAILED" not in response.content.decode()
    skipped = [e for e in logs if e["event"] == "login_recaptcha_skipped"]
    assert skipped == [
        {
            "event": "login_recaptcha_skipped",
            "reason": "local_host",
            "log_level": "info",
        }
    ]


@pytest.mark.integration
@pytest.mark.api
def test_install_without_recaptcha_keys_still_signs_in(
    api_client, organization, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    _account(organization, "member@example.com")
    with patch("accounts.views.signup.RECAPTCHA_ENABLED", False):
        response = _login(api_client, "member@example.com")

    assert "LOGIN_RECAPTCHA_FAILED" not in response.content.decode()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("deployment", ["US", "DEV"])
def test_token_refresh_does_not_skip_on_hosted_localhost(
    api_client, settings, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment
    with patch("accounts.views.user.verify_recaptcha", return_value=False) as verify:
        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": "not-a-token", "recaptcha_response": "token"},
            format="json",
            HTTP_HOST="localhost:8000",
        )

    verify.assert_called_once()
    assert response.status_code == status.HTTP_400_BAD_REQUEST


# A refused token is the client's outcome, not a server fault: each view logs
# one warning naming the refusal, with no fields, and answers as before.
# Outage-level refusals (missing secret, Google unreachable, secret rejected)
# stay at error inside verify_recaptcha; test_recaptcha_checks.py covers them.

GOOGLE_SECRET = "sk-test-sentinel"
CLIENT_TOKEN = "client-token-sentinel"
SERVER_FAULT_LEVELS = {"error", "exception", "critical"}


def _google_answer(answer):
    response = MagicMock()
    response.json.return_value = answer
    response.raise_for_status.return_value = None
    return MagicMock(return_value=response)


def _refused_login(api_client):
    return api_client.post(
        "/accounts/token/",
        {
            "email": "member@example.com",
            "password": PASSWORD,
            "recaptcha_response": CLIENT_TOKEN,
        },
        format="json",
        HTTP_HOST="app.example.com",
    )


def _refused_refresh(api_client):
    return api_client.post(
        "/accounts/token/refresh/",
        {"refresh": "not-a-token", "recaptcha_response": CLIENT_TOKEN},
        format="json",
        HTTP_HOST="app.example.com",
    )


def _refused_signup(api_client):
    with (
        patch.dict(os.environ, {"ENV_TYPE": "test"}),
        patch("accounts.views.signup.is_oss", return_value=False),
    ):
        return api_client.post(
            "/accounts/signup/",
            {
                "email": "new-member@example.com",
                "full_name": "Verification Check",
                "company_name": "",
                "recaptcha_response": CLIENT_TOKEN,
                "allow_email": True,
            },
            format="json",
            HTTP_HOST="app.example.com",
        )


REFUSED_VIEWS = {
    "login": (_refused_login, "login_recaptcha_failed"),
    "refresh": (_refused_refresh, "refresh_recaptcha_failed"),
    "signup": (_refused_signup, "signup_recaptcha_failed"),
}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("post", "event"), list(REFUSED_VIEWS.values()), ids=list(REFUSED_VIEWS)
)
def test_a_refused_token_is_logged_as_a_warning_not_an_error(
    db, api_client, settings, post, event
):
    settings.CLOUD_DEPLOYMENT = "US"
    google = _google_answer(
        {"success": False, "error-codes": ["invalid-input-response"]}
    )
    with (
        patch("accounts.views.signup.RECAPTCHA_ENABLED", True),
        patch("accounts.views.signup.RECAPTCHA_SECRET_KEY", GOOGLE_SECRET),
        patch("accounts.views.signup.requests.post", google),
        capture_logs() as logs,
    ):
        response = post(api_client)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    google.assert_called_once()
    assert [e for e in logs if e["event"] == event] == [
        {"event": event, "log_level": "warning"}
    ]
    rejections = [e for e in logs if e["event"] == "recaptcha_rejected"]
    assert [(e["reason"], e["log_level"]) for e in rejections] == [
        ("invalid", "warning")
    ]
    assert [e for e in logs if e.get("log_level") in SERVER_FAULT_LEVELS] == []
