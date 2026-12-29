"""Marketplace and two-factor error replies carry fixed text, not exception text.

Exception text from these paths can hold marketplace registration tokens,
provider error bodies or email addresses. Each failure below raises with a
synthetic token and address in its message; the reply must hold neither, and
the log event names the exception type without its text.

The marketplace views are called directly: their routes are mounted only off
a self-hosted install, which the test settings may not be.
"""

import json
import uuid
from unittest.mock import MagicMock, patch

import pyotp
import pytest
from django.core.cache import cache
from rest_framework.test import APIRequestFactory
from structlog.testing import capture_logs

from accounts.services.two_factor_challenge import create_challenge
from accounts.tests.test_webauthn_input import credential_envelope
from accounts.views import aws_marketplace as aws_views
from accounts.views import gcp_marketplace as gcp_views

SYNTH_TOKEN = "tok-SYNTHETIC-123"
SYNTH_ADDRESS = "synth.person@example.test"
SYNTH_TEXT = f"provider said {SYNTH_TOKEN} for {SYNTH_ADDRESS}"

FORM = "application/x-www-form-urlencoded"
FORM_TOKEN = "form-token-value"
AWS_FORM_BODY = (
    f"x-amzn-marketplace-token={FORM_TOKEN}&x-amzn-marketplace-product-id=prod-1"
)
GCP_FORM_BODY = f"x-gcp-marketplace-token={FORM_TOKEN}"

_factory = APIRequestFactory()


def _form_post(path, body):
    return _factory.post(path, data=body, content_type=FORM)


def _signup_post(path, onboarding_token="onboarding-token-value"):
    return _factory.post(
        path,
        {
            "onboarding_token": onboarding_token,
            "email": "new.owner@example.test",
            "full_name": "New Owner",
        },
        format="json",
    )


def _assert_fixed_reply(response, fixed_text):
    body = str(response.data)
    assert response.status_code == 400
    assert fixed_text in body
    assert SYNTH_TOKEN not in body
    assert SYNTH_ADDRESS not in body


def _assert_logged(records, event, error_type="RuntimeError"):
    matching = [record for record in records if record["event"] == event]
    assert len(matching) == 1
    assert matching[0]["error_type"] == error_type
    assert not matching[0].get("exc_info")
    assert SYNTH_TOKEN not in repr(records)
    assert SYNTH_ADDRESS not in repr(records)
    # The posted token, or any prefix of it, stays out of every log line.
    assert FORM_TOKEN[:8] not in repr(records)
    return matching[0]


def _aws_service():
    service = MagicMock()
    service.resolve_customer_token.return_value = (
        "customer-1",
        "111122223333",
        "product-code-1",
    )
    return service


class TestAWSVerifyToken:
    path = "/accounts/aws-marketplace/verify-token/"

    def test_failure_after_token_check_gets_fixed_text(self):
        with (
            patch.object(aws_views, "aws_marketplace_service", _aws_service()),
            patch.object(
                aws_views,
                "onboard_aws_customer",
                side_effect=RuntimeError(SYNTH_TEXT),
            ),
            capture_logs() as records,
        ):
            response = aws_views.aws_marketplace_verify_token(
                _form_post(self.path, AWS_FORM_BODY)
            )

        _assert_fixed_reply(response, "Could not verify the marketplace registration.")
        record = _assert_logged(records, "aws_marketplace_verify_token_failed")
        assert record["product_id"] == "prod-1"
        (received,) = [
            r for r in records if r["event"] == "aws_marketplace_verify_token_received"
        ]
        assert received["product_id"] == "prod-1"

    def test_unreadable_form_gets_fixed_text(self):
        with (
            patch("urllib.parse.parse_qs", side_effect=ValueError(SYNTH_TEXT)),
            capture_logs() as records,
        ):
            response = aws_views.aws_marketplace_verify_token(
                _form_post(self.path, AWS_FORM_BODY)
            )

        _assert_fixed_reply(response, "Invalid form data.")
        _assert_logged(records, "aws_marketplace_form_parse_failed", "ValueError")


class TestAWSSignup:
    path = "/accounts/aws-marketplace/signup/"

    @pytest.mark.parametrize("error_class", [RuntimeError, ValueError])
    def test_unexpected_failure_gets_fixed_text(self, error_class):
        with (
            patch.object(
                aws_views,
                "process_aws_onboarding",
                side_effect=error_class(SYNTH_TEXT),
            ),
            capture_logs() as records,
        ):
            response = aws_views.aws_marketplace_signup(_signup_post(self.path))

        _assert_fixed_reply(response, "Could not complete the marketplace sign-up.")
        _assert_logged(records, "aws_marketplace_signup_failed", error_class.__name__)

    def test_known_signup_message_still_reaches_the_caller(self):
        # Real util: an onboarding token that was never issued.
        request = _signup_post(self.path, onboarding_token=uuid.uuid4().hex)

        response = aws_views.aws_marketplace_signup(request)

        body = str(response.data)
        assert response.status_code == 400
        assert "Signup failed: Invalid or expired onboarding token" in body


class TestAWSLaunchSoftware:
    path = "/accounts/aws-marketplace/launch-software/"

    def test_view_failure_gets_fixed_text(self):
        with (
            patch.object(
                aws_views,
                "process_aws_launch_software",
                side_effect=RuntimeError(SYNTH_TEXT),
            ),
            capture_logs() as records,
        ):
            response = aws_views.aws_marketplace_launch_software(
                _form_post(self.path, AWS_FORM_BODY)
            )

        _assert_fixed_reply(response, "Could not complete the marketplace launch.")
        _assert_logged(records, "aws_marketplace_launch_failed")
        events = [record["event"] for record in records]
        assert "aws_marketplace_launch_received" in events

    def test_failure_inside_launch_processing_gets_fixed_text(self):
        service = MagicMock()
        service.resolve_customer_token.side_effect = RuntimeError(SYNTH_TEXT)
        with (
            patch("accounts.aws_marketplace_utils.aws_marketplace_service", service),
            capture_logs() as records,
        ):
            response = aws_views.aws_marketplace_launch_software(
                _form_post(self.path, AWS_FORM_BODY)
            )

        _assert_fixed_reply(response, "Could not process the marketplace launch.")
        _assert_logged(records, "aws_marketplace_launch_processing_failed")

    def test_unreadable_form_gets_fixed_text(self):
        with (
            patch("urllib.parse.parse_qs", side_effect=ValueError(SYNTH_TEXT)),
            capture_logs() as records,
        ):
            response = aws_views.aws_marketplace_launch_software(
                _form_post(self.path, AWS_FORM_BODY)
            )

        _assert_fixed_reply(response, "Invalid or expired AWS Marketplace token")
        _assert_logged(records, "aws_marketplace_form_parse_failed", "ValueError")


class TestGCPVerifyToken:
    path = "/accounts/gcp-marketplace/verify-token/"

    def test_failure_after_token_check_gets_fixed_text(self):
        with (
            patch.object(
                gcp_views,
                "verify_marketplace_token",
                return_value=("acct-1", "", "aud.example.test"),
            ),
            patch.object(
                gcp_views, "onboard_account", side_effect=RuntimeError(SYNTH_TEXT)
            ),
            capture_logs() as records,
        ):
            response = gcp_views.gcp_marketplace_verify_token(
                _form_post(self.path, GCP_FORM_BODY)
            )

        _assert_fixed_reply(response, "Could not verify the marketplace registration.")
        record = _assert_logged(records, "gcp_marketplace_verify_token_failed")
        assert record["account_id"] == "acct-1"

    def test_rejected_token_logs_its_aud_but_not_the_error_text(self):
        with (
            patch.object(
                gcp_views,
                "verify_marketplace_token",
                side_effect=ValueError(SYNTH_TEXT),
            ),
            capture_logs() as records,
        ):
            response = gcp_views.gcp_marketplace_verify_token(
                _form_post(self.path, GCP_FORM_BODY)
            )

        _assert_fixed_reply(response, "Invalid or expired GCP Marketplace token")
        record = _assert_logged(records, "gcp_marketplace_token_invalid", "ValueError")
        # The posted value is not a JWT, so its aud reads as unreadable.
        assert record["token_aud"] == "<unreadable>"
        assert "reason" not in record

    def test_unreadable_form_gets_fixed_text(self):
        with (
            patch("urllib.parse.parse_qs", side_effect=ValueError(SYNTH_TEXT)),
            capture_logs() as records,
        ):
            response = gcp_views.gcp_marketplace_verify_token(
                _form_post(self.path, GCP_FORM_BODY)
            )

        _assert_fixed_reply(response, "Invalid form data.")
        _assert_logged(records, "gcp_marketplace_form_parse_failed", "ValueError")


class TestGCPSignup:
    path = "/accounts/gcp-marketplace/signup/"

    @pytest.mark.parametrize("error_class", [RuntimeError, ValueError])
    def test_unexpected_failure_gets_fixed_text(self, error_class):
        with (
            patch.object(
                gcp_views, "process_signup", side_effect=error_class(SYNTH_TEXT)
            ),
            capture_logs() as records,
        ):
            response = gcp_views.gcp_marketplace_signup(_signup_post(self.path))

        _assert_fixed_reply(response, "Could not complete the marketplace sign-up.")
        _assert_logged(records, "gcp_marketplace_signup_failed", error_class.__name__)

    def test_known_signup_message_still_reaches_the_caller(self):
        # Real util: an onboarding token that was never issued.
        request = _signup_post(self.path, onboarding_token=uuid.uuid4().hex)

        response = gcp_views.gcp_marketplace_signup(request)

        assert response.status_code == 400
        assert "Invalid or expired onboarding token" in str(response.data)


@pytest.mark.django_db
class TestTOTPSetup:
    path = "/accounts/2fa/totp/setup/"

    def test_unexpected_value_error_gets_fixed_text(self, signed_in_client, user):
        with (
            patch(
                "accounts.views.two_factor_views.create_totp_device",
                side_effect=ValueError(SYNTH_TEXT),
            ),
            capture_logs() as records,
        ):
            response = signed_in_client.post(self.path)

        body = response.content.decode()
        assert response.status_code == 400
        assert "Could not complete the two-factor step." in body
        assert SYNTH_TOKEN not in body
        assert SYNTH_ADDRESS not in body
        from accounts.services.two_factor_challenge import hashed_user_id

        record = _assert_logged(records, "totp_setup_failed", "ValueError")
        assert record["user_id_hash"] == hashed_user_id(user.id)
        assert "user_id" not in record

    def test_known_setup_message_still_reaches_the_caller(self, signed_in_client):
        secret = signed_in_client.post(self.path).json()["secret"]
        signed_in_client.post(
            "/accounts/2fa/totp/confirm/", {"code": pyotp.TOTP(secret).now()}
        )

        response = signed_in_client.post(self.path)

        assert response.status_code == 400
        assert (
            "A confirmed TOTP device already exists for this user."
            in response.content.decode()
        )


@pytest.mark.django_db
class TestPasskeyVerify:
    path = "/accounts/2fa/verify/passkey/"

    def test_failed_assertion_logs_no_exception_text(self, api_client, user):
        session_id = f"error-text-{uuid.uuid4().hex}"
        cache.set(
            f"webauthn_auth_challenge:{session_id}",
            json.dumps({"challenge": "dGVzdA", "user_id": str(user.id)}),
            timeout=120,
        )
        with (
            patch(
                "accounts.views.two_factor_views.verify_authentication",
                side_effect=RuntimeError(SYNTH_TEXT),
            ),
            capture_logs() as records,
        ):
            response = api_client.post(
                self.path,
                {
                    "challenge_token": create_challenge(user, ["passkey"]),
                    "credential": credential_envelope(),
                    "session_id": session_id,
                },
                format="json",
            )

        body = response.content.decode()
        assert response.status_code == 400
        assert "Passkey verification failed." in body
        assert SYNTH_TOKEN not in body
        from accounts.services.two_factor_challenge import hashed_user_id

        record = _assert_logged(records, "passkey_2fa_verification_failed")
        assert record["user_id_hash"] == hashed_user_id(user.id)
        assert "user_id" not in record
        assert "error" not in record
