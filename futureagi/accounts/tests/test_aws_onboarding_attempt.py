"""AWS registration exchanges its redirect before waiting for human input."""

import json
import time
import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import RequestFactory

from accounts import aws_marketplace_utils as utils
from accounts.models.aws_marketplace import AWSMarketplaceCustomer
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services.handoff_exchange import HandoffRefused, issue, redeem
from accounts.views import aws_marketplace as views


@pytest.fixture(autouse=True)
def isolated_onboarding(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"aws-form-{uuid.uuid4()}",
        }
    }
    settings.APP_BASE_URL = "https://app.example.test"
    cache.clear()
    yield
    cache.clear()


def start_attempt():
    original = "synthetic-purchase-session"
    cache.set(
        f"aws_onboard:{original}",
        {"customer_identifier": "synthetic-customer", "product_code": "test-product"},
        timeout=900,
    )
    code = issue("aws_marketplace_onboarding", {"onboarding_token": original})
    response = views.AWSOnboardingExchangeView.as_view()(
        RequestFactory().post(
            "/accounts/aws-marketplace/onboarding-exchange/",
            json.dumps({"code": code}),
            content_type="application/json",
            HTTP_ORIGIN="https://app.example.test",
        )
    )
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    assert response["Referrer-Policy"] == "no-referrer"
    attempt = response.data["onboarding_attempt"]
    assert attempt not in (code, original)
    with pytest.raises(HandoffRefused):
        redeem(code, "aws_marketplace_onboarding")
    return attempt


def signup(attempt, email="person@example.test"):
    return views.aws_marketplace_signup(
        RequestFactory().post(
            "/",
            json.dumps(
                {"onboarding_token": attempt, "email": email, "full_name": "Test Buyer"}
            ),
            content_type="application/json",
        )
    )


def test_form_can_submit_after_redirect_code_expires():
    attempt = start_attempt()
    later = time.time() + 61
    with (
        patch("time.time", return_value=later),
        patch.object(
            views, "process_aws_onboarding", return_value="person@example.test"
        ) as process,
    ):
        assert signup(attempt).status_code == 200
        assert signup(attempt).status_code == 400
    process.assert_called_once_with(
        "synthetic-purchase-session", "person@example.test", "Test Buyer"
    )


# The previous release's web app never exchanges the redirect code. It sends the
# code itself with the form, however long the buyer took to fill it in.
def test_previous_web_app_submits_the_redirect_code_after_a_slow_form():
    code = issue("aws_marketplace_onboarding", {"onboarding_token": "purchase"})
    with (
        patch("time.time", return_value=time.time() + 14 * 60),
        patch.object(
            views,
            "process_aws_onboarding",
            side_effect=[
                ValueError("An account with this email already exists"),
                "new@example.test",
            ],
        ) as process,
    ):
        assert signup(code, "existing@example.test").status_code == 400
        assert signup(code, "new@example.test").status_code == 200
        with pytest.raises(HandoffRefused):
            redeem(code, "aws_marketplace_onboarding")
    assert [call.args[0] for call in process.call_args_list] == ["purchase"] * 2


@pytest.mark.django_db
def test_previous_web_app_can_submit_again_after_a_server_error():
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="synthetic-retry-customer",
        customer_aws_account_id="123456789012",
        product_code="test-product",
        organization=Organization.objects.create(name="Synthetic retry org"),
    )
    purchase = utils.create_onboarding_token(
        customer, customer.customer_identifier, customer.product_code
    )
    code = issue("aws_marketplace_onboarding", {"onboarding_token": purchase})
    buyers = User.objects.filter(email="buyer@corp.example")
    with (
        patch.object(utils, "_fetch_entitlements", return_value=[]),
        patch(
            "tfc.temporal.drop_in.start_activity",
            side_effect=[TimeoutError("synthetic"), "started"],
        ),
    ):
        failed = signup(code, "buyer@corp.example")
        assert failed.status_code == 400
        assert "Could not complete the marketplace sign-up." in str(failed.data)
        assert not buyers.exists()
        assert signup(code, "buyer@corp.example").status_code == 200
        assert buyers.count() == 1
        assert signup(code, "second@corp.example").status_code == 400
    assert not User.objects.filter(email="second@corp.example").exists()


def test_redirect_code_ends_with_the_purchase_session():
    code = issue("aws_marketplace_onboarding", {"onboarding_token": "purchase"})
    with patch("time.time", return_value=time.time() + 901):
        response = signup(code)
    assert response.status_code == 400
    assert "Invalid or expired onboarding token" in str(response.data)


def test_a_login_code_still_ends_after_a_minute():
    code = issue("sso", {"access": "synthetic-access", "refresh": None})
    with (
        patch("time.time", return_value=time.time() + 61),
        patch("accounts.services.handoff_exchange._binder_matches", return_value=True),
        pytest.raises(HandoffRefused),
    ):
        redeem(code, "sso")


def test_correcting_existing_email_reuses_form_attempt():
    attempt = start_attempt()
    with patch.object(
        views,
        "process_aws_onboarding",
        side_effect=[
            ValueError("An account with this email already exists"),
            "new@example.test",
        ],
    ) as process:
        rejected = signup(attempt, "existing@example.test")
        assert rejected.status_code == 400
        assert "An account with this email already exists" in str(rejected.data)
        assert signup(attempt, "new@example.test").status_code == 200
        assert signup(attempt, "new@example.test").status_code == 400
    assert process.call_count == 2


def test_launch_software_signup_redirect_uses_single_use_exchange_code():
    import urllib.parse

    raw_token = "raw-launch-onboarding-session"
    cache.set(
        f"aws_onboard:{raw_token}",
        {"customer_identifier": "synthetic-customer", "product_code": "test-product"},
        timeout=900,
    )
    request = RequestFactory().post(
        "/accounts/aws-marketplace/launch-software/",
        data=urllib.parse.urlencode({"x-amzn-marketplace-token": "reg-token"}),
        content_type="application/x-www-form-urlencoded",
    )
    with patch.object(
        views,
        "process_aws_launch_software",
        return_value=({"action": "signup", "onboarding_token": raw_token}, None),
    ):
        response = views.aws_marketplace_launch_software(request)

    assert response.status_code == 302
    assert response["Cache-Control"] == "no-store"
    assert response["Referrer-Policy"] == "no-referrer"
    location = urllib.parse.urlparse(response["Location"])
    assert location.path == "/auth/jwt/register"
    code = urllib.parse.parse_qs(location.query)["onboarding_token"][0]
    assert code != raw_token
    assert cache.get(f"aws_onboard:{code}") is None

    exchange_response = views.AWSOnboardingExchangeView.as_view()(
        RequestFactory().post(
            "/accounts/aws-marketplace/onboarding-exchange/",
            json.dumps({"code": code}),
            content_type="application/json",
            HTTP_ORIGIN="https://app.example.test",
        )
    )
    assert exchange_response.status_code == 200
    assert exchange_response["Cache-Control"] == "no-store"
    assert exchange_response["Referrer-Policy"] == "no-referrer"
    attempt = exchange_response.data["onboarding_attempt"]
    assert attempt not in (code, raw_token)
    with pytest.raises(HandoffRefused):
        redeem(code, views.KIND_AWS_ONBOARDING)


def test_attempt_does_not_extend_purchase_session():
    attempt = start_attempt()
    cache.delete("aws_onboard:synthetic-purchase-session")
    with patch.object(views, "process_aws_onboarding") as process:
        response = signup(attempt)
    assert response.status_code == 400
    assert "Invalid or expired onboarding token" in str(response.data)
    process.assert_not_called()


def test_attempt_expires_after_fifteen_minutes():
    attempt = start_attempt()
    later = time.time() + 901
    with (
        patch("time.time", return_value=later),
        patch.object(views, "process_aws_onboarding") as process,
    ):
        assert signup(attempt).status_code == 400
    process.assert_not_called()


def test_concurrent_submit_cannot_process_the_same_attempt_twice():
    attempt = start_attempt()
    competing_responses = []

    def process(*_args):
        competing_responses.append(signup(attempt))
        return "person@example.test"

    with patch.object(
        views, "process_aws_onboarding", side_effect=process
    ) as process_mock:
        assert signup(attempt).status_code == 200
    assert competing_responses[0].status_code == 400
    process_mock.assert_called_once()
