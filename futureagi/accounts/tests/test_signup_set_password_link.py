"""
An account created without a password gets a set-password link, never a
password.

Covers first_signup, the welcome email, the post-registration activity
arguments, the GCP Marketplace signup and the reset-confirm endpoint used by
the welcome link. AWS Marketplace is covered in test_demo_seed_recovery.py.
"""

import re
from unittest.mock import patch

import pytest
from django.contrib.auth.hashers import check_password
from django.core import mail
from rest_framework import status

LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
CONSOLE = "django.core.mail.backends.console.EmailBackend"
BASE_URL = "http://localhost:3000"
LINK_RE = re.compile(
    re.escape(BASE_URL) + r"/auth/jwt/verify/([A-Za-z0-9_\-=]+)/([A-Za-z0-9_\-=]+)"
)
NEW_PASSWORD = "Synthetic-Owner-Pass-7319!"
# Letters and digits only, so HTML escaping cannot hide it in the email.
PASSWORD_MARKER = "SyntheticGeneratedPass4821"


def _deliver_mail(settings):
    """Mail lands in the locmem outbox; links use a fixed base URL."""
    settings.EMAIL_BACKEND = LOCMEM
    settings.APP_BASE_URL = BASE_URL


def _no_generated_password():
    """Fail the test if any code path generates a password to hand out."""
    return patch(
        "accounts.utils.generate_password",
        side_effect=AssertionError("a password was generated"),
    )


def _password_source(marker=None):
    """Without a marker, generating a password fails the test. With one, any
    generated password is the marker, so a test can look for it in the email."""
    if marker is None:
        return _no_generated_password()
    return patch("accounts.utils.generate_password", return_value=marker)


def _signup_without_password(email, capture, marker=None):
    from accounts.utils import first_signup

    with (
        _password_source(marker),
        patch("accounts.utils.process_post_registration") as dispatch,
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
        patch("accounts.utils._record_signup_api_key_event"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
    ):
        with capture(execute=True):
            user = first_signup(
                {"email": email, "full_name": "Synthetic Owner", "company_name": ""}
            )
    return user, dispatch


def _send_welcome(user, marker=None):
    """Run the post-registration step the activity runs, minus third parties."""
    from accounts.utils import _run_post_registration

    with (
        _password_source(marker),
        patch.dict("os.environ", {"ENV_TYPE": "local"}),
        patch("accounts.utils._dispatch_demo_seeding"),
    ):
        _run_post_registration(user.id)


@pytest.mark.django_db
class TestSignupWithoutPassword:
    def test_account_has_unusable_password(self, django_capture_on_commit_callbacks):
        user, _ = _signup_without_password(
            "no-password-owner@example.com", django_capture_on_commit_callbacks
        )

        user.refresh_from_db()
        assert not user.has_usable_password()

    def test_activity_gets_only_the_user_id(self, django_capture_on_commit_callbacks):
        user, dispatch = _signup_without_password(
            "ids-only-owner@example.com", django_capture_on_commit_callbacks
        )

        dispatch.assert_called_once_with(user.id)

    def test_activity_start_arguments_hold_only_ids(self, organization):
        from accounts.models import User
        from accounts.utils import process_post_registration

        user = User.objects.create_user(
            email="start-args-owner@example.com",
            name="Synthetic Owner",
            organization=organization,
        )
        with (
            patch("tfc.temporal.drop_in.start_activity") as start,
            patch("accounts.models.demo_seed.DemoSeedRequest.objects.get_or_create"),
        ):
            process_post_registration(user.id, organization_id=organization.id)

        # The None placeholder keeps previous-release workers working for one
        # release; it carries nothing.
        assert start.call_args.kwargs["args"] == (user.id, None)
        assert start.call_args.kwargs["kwargs"] == {
            "organization_id": str(organization.id)
        }


@pytest.mark.django_db
class TestWelcomeEmail:
    @pytest.fixture(autouse=True)
    def _mail_is_delivered(self, settings):
        _deliver_mail(settings)

    def test_body_has_reset_purpose_link_and_no_password(
        self, django_capture_on_commit_callbacks
    ):
        from accounts.authentication import decrypt_message
        from accounts.models.auth_token import (
            PASSWORD_RESET_ORIGIN,
            PASSWORD_RESET_PURPOSE,
            AuthToken,
        )

        # Any password generated on this path would be PASSWORD_MARKER.
        user, _ = _signup_without_password(
            "welcome-link-owner@example.com",
            django_capture_on_commit_callbacks,
            marker=PASSWORD_MARKER,
        )
        mail.outbox = []

        _send_welcome(user, marker=PASSWORD_MARKER)

        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == ["welcome-link-owner@example.com"]
        html = message.alternatives[0][0]
        found = LINK_RE.search(html)
        assert found, "welcome email has no set-password link"
        payload = decrypt_message(found.group(2))
        assert payload["purpose"] == PASSWORD_RESET_PURPOSE
        assert payload["user_id"] == str(user.id)
        row = AuthToken.objects.get(id=payload["id"])
        assert row.auth_origin == PASSWORD_RESET_ORIGIN
        assert row.is_active
        # Neither rendered part of the email carries a password or the old
        # panel.
        for body in (html, message.body):
            assert body.strip()
            assert PASSWORD_MARKER not in body
            assert "Temporary Credentials" not in body
            assert "Rotate this" not in body
        assert "Forgot password" in message.body

    def test_stated_lifetime_matches_the_enforced_one(
        self, django_capture_on_commit_callbacks
    ):
        from accounts.authentication import decrypt_message
        from accounts.models.auth_token import (
            WELCOME_LINK_CLAIM,
            WELCOME_LINK_EXPIRATION_MINUTES,
        )

        user, _ = _signup_without_password(
            "welcome-lifetime-owner@example.com", django_capture_on_commit_callbacks
        )
        mail.outbox = []

        _send_welcome(user)

        html = mail.outbox[0].alternatives[0][0]
        payload = decrypt_message(LINK_RE.search(html).group(2))
        assert payload[WELCOME_LINK_CLAIM] is True
        days = WELCOME_LINK_EXPIRATION_MINUTES // (24 * 60)
        assert days >= 1
        assert f"expires after {days} day" in html

    def test_account_with_a_password_gets_no_welcome_email(self, user):
        mail.outbox = []

        _send_welcome(user)

        assert mail.outbox == []

    def test_previous_release_job_sends_link_to_account_with_password(self, user):
        """A job from the previous release (truthy second argument) sends the
        link, although that release gave the account a password. The value of
        the argument appears nowhere in the email."""
        from tfc.temporal.background_tasks.activities import (
            run_post_registration_activity,
        )

        legacy_value = "SyntheticQueuedValue5530"
        mail.outbox = []

        with (
            _no_generated_password(),
            patch.dict("os.environ", {"ENV_TYPE": "local"}),
            patch("accounts.utils._dispatch_demo_seeding"),
        ):
            run_post_registration_activity._original_func(str(user.id), legacy_value)

        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == [user.email]
        html = message.alternatives[0][0]
        assert LINK_RE.search(html), "welcome email has no set-password link"
        for body in (html, message.body):
            assert legacy_value not in body

    def test_new_job_shape_keeps_the_password_rule(self, user):
        """No second argument, or the None placeholder new senders pass: an
        account that has a password gets no welcome email."""
        from tfc.temporal.background_tasks.activities import (
            run_post_registration_activity,
        )

        mail.outbox = []

        with (
            _no_generated_password(),
            patch.dict("os.environ", {"ENV_TYPE": "local"}),
            patch("accounts.utils._dispatch_demo_seeding"),
        ):
            run_post_registration_activity._original_func(str(user.id))
            run_post_registration_activity._original_func(str(user.id), None)

        assert mail.outbox == []

    def test_no_link_is_minted_where_mail_is_not_delivered(
        self, organization, settings
    ):
        from accounts.models import User
        from accounts.models.auth_token import AuthToken

        settings.EMAIL_BACKEND = CONSOLE

        user = User.objects.create_user(
            email="console-owner@example.com",
            name="Synthetic Owner",
            organization=organization,
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])

        with patch("accounts.utils.email_helper") as send:
            _send_welcome(user)

        send.assert_not_called()
        assert not AuthToken.objects.filter(user=user).exists()


@pytest.mark.django_db
class TestWelcomeLinkSetsThePassword:
    @pytest.fixture(autouse=True)
    def _mail_is_delivered(self, settings):
        _deliver_mail(settings)

    def test_reset_confirm_with_welcome_link_sets_password(
        self, api_client, django_capture_on_commit_callbacks
    ):
        user, _ = _signup_without_password(
            "first-password-owner@example.com", django_capture_on_commit_callbacks
        )
        mail.outbox = []
        _send_welcome(user)
        uidb64, token = LINK_RE.search(mail.outbox[0].alternatives[0][0]).groups()

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        user.refresh_from_db()
        assert user.has_usable_password()
        assert check_password(NEW_PASSWORD, user.password)

        # The link works once.
        other = NEW_PASSWORD + "x"
        again = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": other, "repeat_password": other},
            format="json",
        )
        assert again.status_code != status.HTTP_200_OK
        user.refresh_from_db()
        assert check_password(NEW_PASSWORD, user.password)

    @pytest.mark.parametrize(
        "new_password, repeat_password",
        [
            ("Different-Pass-1!", "Mismatch-Pass-2!"),
            ("short", "short"),
            (NEW_PASSWORD, NEW_PASSWORD),
        ],
    )
    def test_expired_setup_link_is_rejected_before_password_checks(
        self,
        api_client,
        django_capture_on_commit_callbacks,
        new_password,
        repeat_password,
    ):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.models.auth_token import AuthToken
        from accounts.views.signup import WELCOME_LINK_EXPIRATION_MINUTES

        user, _ = _signup_without_password(
            "expired-link-owner@example.com", django_capture_on_commit_callbacks
        )
        mail.outbox = []
        _send_welcome(user)
        uidb64, token = LINK_RE.search(mail.outbox[0].alternatives[0][0]).groups()

        AuthToken.objects.filter(user=user).update(
            last_used_at=timezone.now()
            - timedelta(minutes=WELCOME_LINK_EXPIRATION_MINUTES + 1)
        )

        with patch(
            "accounts.views.signup.check_password",
            side_effect=AssertionError("password check ran on expired link"),
        ):
            response = api_client.post(
                f"/accounts/password-reset-confirm/{uidb64}/{token}/",
                {"new_password": new_password, "repeat_password": repeat_password},
                format="json",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "expired" in response.content.decode().lower()

    def test_welcome_link_outlives_the_reset_lifetime(
        self, api_client, django_capture_on_commit_callbacks
    ):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.models.auth_token import AuthToken
        from accounts.views.signup import PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES

        user, _ = _signup_without_password(
            "late-welcome-owner@example.com", django_capture_on_commit_callbacks
        )
        mail.outbox = []
        _send_welcome(user)
        uidb64, token = LINK_RE.search(mail.outbox[0].alternatives[0][0]).groups()

        AuthToken.objects.filter(user=user).update(
            last_used_at=timezone.now()
            - timedelta(minutes=PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES + 1)
        )

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        user.refresh_from_db()
        assert check_password(NEW_PASSWORD, user.password)

    def test_forgot_password_link_keeps_the_reset_lifetime(
        self, api_client, django_capture_on_commit_callbacks
    ):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.authentication import decrypt_message
        from accounts.models.auth_token import WELCOME_LINK_CLAIM, AuthToken
        from accounts.services import password_reset
        from accounts.views.signup import PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES

        user, _ = _signup_without_password(
            "late-reset-owner@example.com", django_capture_on_commit_callbacks
        )
        with patch.object(password_reset, "track_mixpanel_event"):
            issued = password_reset.issue_password_reset(user.email)
        assert issued is not None
        assert WELCOME_LINK_CLAIM not in decrypt_message(issued.token)

        AuthToken.objects.filter(id=issued.link_id).update(
            last_used_at=timezone.now()
            - timedelta(minutes=PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES + 1)
        )

        response = api_client.post(
            f"/accounts/password-reset-confirm/{issued.uid}/{issued.token}/",
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "expired" in response.content.decode().lower()
        user.refresh_from_db()
        assert not user.has_usable_password()


@pytest.mark.django_db
def test_gcp_marketplace_signup_has_unusable_password_and_ids_only():
    from accounts import gcp_marketplace_utils as marketplace
    from accounts.models import Organization
    from accounts.models.gcp_marketplace import GCPMarketplaceAccount

    org = Organization.objects.create(name="Synthetic GCP customer")
    account = GCPMarketplaceAccount.objects.create(
        procurement_account_id="synthetic-procurement-setpw",
        organization=org,
    )
    token = marketplace._mint_onboarding_token(account)

    with (
        _no_generated_password(),
        patch.object(marketplace, "_finish_signup"),
        patch("tfc.temporal.drop_in.start_activity") as start,
    ):
        user = marketplace.process_signup(
            token, "gcp-owner@example.com", "Synthetic GCP Owner"
        )

    user.refresh_from_db()
    assert not user.has_usable_password()
    assert start.call_args.kwargs["args"] == (user.id, None)
    assert start.call_args.kwargs["kwargs"] == {"organization_id": str(org.id)}


@pytest.mark.django_db
def test_aws_marketplace_account_has_unusable_password():
    from accounts.aws_marketplace_utils import _create_user_account
    from accounts.models import Organization
    from accounts.models.aws_marketplace import AWSMarketplaceCustomer

    org = Organization.objects.create(name="Synthetic AWS customer")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="synthetic-aws-setpw",
        customer_aws_account_id="000000000000",
        product_code="synthetic",
        organization=org,
    )

    with _no_generated_password():
        user = _create_user_account("aws-owner@example.com", "AWS Owner", customer)

    user.refresh_from_db()
    assert not user.has_usable_password()
