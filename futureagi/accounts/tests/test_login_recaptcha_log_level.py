"""Log level of a refused login reCAPTCHA check.

An uptime check (User-Agent "GoogleStackdriverMonitoring-UptimeChecks...")
posting without a token logs one info event. Every other refusal, including an
uptime check whose token was sent and rejected, keeps the error log. The
response is the same in every case.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework import status

PASSWORD = "testpassword123"
EMAIL = "member@example.com"
UPTIME_USER_AGENT = (
    "GoogleStackdriverMonitoring-UptimeChecks(https://cloud.google.com/monitoring)"
)
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
EXPECTED_RESULT = {
    "error": "reCAPTCHA verification failed",
    "error_code": "LOGIN_RECAPTCHA_FAILED",
}


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def hosted_deployment(settings):
    settings.CLOUD_DEPLOYMENT = "US"


def _login(api_client, user_agent, token=None):
    body = {"email": EMAIL, "password": PASSWORD}
    if token is not None:
        body["recaptcha_response"] = token
    with (
        patch("accounts.views.user.verify_recaptcha", return_value=False),
        patch("accounts.views.user.logger") as logger,
    ):
        response = api_client.post(
            "/accounts/token/",
            body,
            format="json",
            HTTP_HOST="app.example.com",
            HTTP_USER_AGENT=user_agent,
        )
    return response, logger


def _assert_refused(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["result"] == EXPECTED_RESULT


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("token", [None, ""])
def test_uptime_check_without_token_logs_info(api_client, token):
    response, logger = _login(api_client, UPTIME_USER_AGENT, token=token)

    _assert_refused(response)
    logger.info.assert_called_once_with(
        "recaptcha_probe_without_token", reason="missing_token"
    )
    logger.error.assert_not_called()


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("token", [None, ""])
def test_uptime_check_response_matches_browser_response(api_client, token):
    probe_response, _ = _login(api_client, UPTIME_USER_AGENT, token=token)
    browser_response, _ = _login(api_client, BROWSER_USER_AGENT, token=token)

    _assert_refused(probe_response)
    assert probe_response.status_code == browser_response.status_code
    assert probe_response.json() == browser_response.json()


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("token", [None, ""])
def test_browser_without_token_logs_error(api_client, token):
    response, logger = _login(api_client, BROWSER_USER_AGENT, token=token)

    _assert_refused(response)
    logger.error.assert_called_once_with(
        "recaptcha verification failed", reason="missing_token"
    )
    logger.info.assert_not_called()


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("user_agent", ["", None])
def test_missing_user_agent_without_token_logs_error(api_client, user_agent):
    body = {"email": EMAIL, "password": PASSWORD}
    extra = {} if user_agent is None else {"HTTP_USER_AGENT": user_agent}
    with (
        patch("accounts.views.user.verify_recaptcha", return_value=False),
        patch("accounts.views.user.logger") as logger,
    ):
        response = api_client.post(
            "/accounts/token/",
            body,
            format="json",
            HTTP_HOST="app.example.com",
            **extra,
        )

    _assert_refused(response)
    logger.error.assert_called_once_with(
        "recaptcha verification failed", reason="missing_token"
    )
    logger.info.assert_not_called()


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("user_agent", [UPTIME_USER_AGENT, BROWSER_USER_AGENT])
def test_rejected_token_logs_error(api_client, user_agent):
    response, logger = _login(api_client, user_agent, token="token")

    _assert_refused(response)
    logger.error.assert_called_once_with(
        "recaptcha verification failed", reason="rejected"
    )
    logger.info.assert_not_called()


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("token", [None, ""])
def test_uptime_check_without_token_still_counts_as_a_failed_sign_in(
    api_client, token
):
    # The sign-in throttle charges every attempt and refunds only when
    # _sign_in_failed is false, so the probe must keep counting as a failure.
    from django.test import RequestFactory

    from accounts.authentication import AuthMonitoringMiddleware

    response, _logger = _login(api_client, UPTIME_USER_AGENT, token)
    request = RequestFactory().post("/accounts/token/")

    assert AuthMonitoringMiddleware._sign_in_failed(request, response)
