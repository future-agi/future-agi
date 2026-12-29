"""Unit tests for structured, PII-free sign-up outcome logging."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIRequestFactory
from structlog.testing import capture_logs

from accounts.utils import WorkEmailRequired
from accounts.views.signup import user_signup

factory = APIRequestFactory()

TEST_WORK_EMAIL = "synthetic-signup-user@acme-corp.test"
TEST_PERSONAL_EMAIL = "synthetic-signup-user@gmail.com"
TEST_FULL_NAME = "Synthetic Person Name"
TEST_PASSWORD = "SuperSecretPassword123!"
TEST_TOKEN = "synthetic-recaptcha-secret-token"


def _post_signup(payload):
    return factory.post("/accounts/signup/", payload, format="json")


def _serialized_logs(records) -> str:
    return repr(records)


@pytest.mark.unit
def test_serializer_validation_error_logs_reason_and_fields_without_pii():
    with capture_logs() as records:
        response = user_signup(
            _post_signup(
                {
                    "email": "not-an-email",
                    "full_name": "   ",
                    "password": TEST_PASSWORD,
                    "recaptcha_response": TEST_TOKEN,
                }
            )
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    rejected = [r for r in records if r["event"] == "signup_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "serializer_validation"
    assert rejected[0]["status_code"] == status.HTTP_400_BAD_REQUEST
    assert sorted(rejected[0]["error_fields"]) == ["email", "full_name"]

    dumped = _serialized_logs(records)
    assert "not-an-email" not in dumped
    assert TEST_PASSWORD not in dumped
    assert TEST_TOKEN not in dumped


@pytest.mark.unit
def test_existing_email_uniform_response_logs_reason_without_pii():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip"]),
        ),
        patch("accounts.views.signup._refund_signup_slots"),
        patch("accounts.views.signup.first_signup") as first_signup,
        # The value checks read the database; these values pass them.
        patch("accounts.views.signup.check_signup_values"),
        capture_logs() as records,
    ):
        response = user_signup(
            _post_signup(
                {
                    "email": TEST_WORK_EMAIL,
                    "full_name": TEST_FULL_NAME,
                    "recaptcha_response": TEST_TOKEN,
                }
            )
        )

    assert response.status_code == status.HTTP_200_OK
    first_signup.assert_not_called()

    rejected = [r for r in records if r["event"] == "signup_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "existing_email"
    assert rejected[0]["email_domain_kind"] == "company"

    dumped = _serialized_logs(records)
    assert TEST_WORK_EMAIL not in dumped
    assert TEST_FULL_NAME not in dumped
    assert TEST_TOKEN not in dumped


@pytest.mark.unit
def test_work_email_and_model_validation_refusals_log_without_pii():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = False
    user_qs = MagicMock()
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict("os.environ", {"ENV_TYPE": "local"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup.check_signup_values",
            side_effect=WorkEmailRequired(),
        ),
        capture_logs() as records,
    ):
        response = user_signup(
            _post_signup(
                {
                    "email": TEST_PERSONAL_EMAIL,
                    "full_name": TEST_FULL_NAME,
                    "recaptcha_response": TEST_TOKEN,
                }
            )
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    personal = [r for r in records if r["event"] == "signup_rejected_personal_email"]
    assert len(personal) == 1
    assert personal[0]["reason"] == "work_email_required"
    assert personal[0]["email_domain_kind"] == "shared_provider"
    assert TEST_PERSONAL_EMAIL not in _serialized_logs(records)
    assert TEST_FULL_NAME not in _serialized_logs(records)

    with (
        patch.dict("os.environ", {"ENV_TYPE": "local"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup.check_signup_values",
            side_effect=DRFValidationError({"password": ["Too common."]}),
        ),
        capture_logs() as records,
    ):
        response = user_signup(
            _post_signup(
                {
                    "email": TEST_WORK_EMAIL,
                    "full_name": TEST_FULL_NAME,
                    "password": TEST_PASSWORD,
                    "recaptcha_response": TEST_TOKEN,
                }
            )
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    invalid = [r for r in records if r["event"] == "signup_validation_failed"]
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "model_validation"
    assert invalid[0]["error_fields"] == ["password"]
    assert TEST_WORK_EMAIL not in _serialized_logs(records)
    assert TEST_PASSWORD not in _serialized_logs(records)


@pytest.mark.unit
def test_signup_success_logs_outcome_without_email_or_name_pii():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = False
    user_qs = MagicMock()
    user_qs.filter.return_value = filter_qs
    created_user = SimpleNamespace(id="user-1", organization_id="org-1")

    with (
        patch.dict("os.environ", {"ENV_TYPE": "local"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup", return_value=created_user),
        patch("accounts.views.signup.check_signup_values"),
        capture_logs() as records,
    ):
        response = user_signup(
            _post_signup(
                {
                    "email": TEST_WORK_EMAIL,
                    "full_name": TEST_FULL_NAME,
                    "recaptcha_response": TEST_TOKEN,
                }
            )
        )

    assert response.status_code == status.HTTP_200_OK
    succeeded = [r for r in records if r["event"] == "signup_succeeded"]
    assert len(succeeded) == 1
    assert succeeded[0]["email_domain_kind"] == "company"
    assert succeeded[0]["oss_mode"] is False

    dumped = _serialized_logs(records)
    assert TEST_WORK_EMAIL not in dumped
    assert TEST_FULL_NAME not in dumped
    assert TEST_TOKEN not in dumped
