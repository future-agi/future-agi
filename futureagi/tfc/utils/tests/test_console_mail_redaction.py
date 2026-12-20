"""Tests verifying console mail fallback omits body/credentials and masks recipients."""

import io
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.mail.backends.console import EmailBackend as ConsoleEmailBackend
from django.test import override_settings
from structlog.testing import capture_logs

from accounts.models import User
from accounts.utils import _run_post_registration, send_invite_email, send_signup_email
from tfc.utils import email_unsubscribe
from tfc.utils.email import (
    _send,
    email_delivery_configured,
    email_helper,
    redact_email_address,
)

CONSOLE_BACKEND = "django.core.mail.backends.console.EmailBackend"
LOCMEM_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
OMITTED_BODY_NOTICE = "[email body omitted in console fallback]"


@pytest.mark.django_db
class TestRealSignupInviteAndNotificationConsoleFallback:
    @override_settings(EMAIL_BACKEND=CONSOLE_BACKEND)
    def test_post_registration_signup_mail_skips_minting_on_console_backend(
        self, organization, capsys
    ):
        from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken

        recipient_email = "ada.lovelace@example.com"
        signup_user = User.objects.create_user(
            email=recipient_email,
            password=None,
            name="Ada Lovelace",
            organization=organization,
        )
        signup_user.set_unusable_password()
        signup_user.save(update_fields=["password"])

        with (
            patch.dict("os.environ", {"ENV_TYPE": "local"}),
            patch("accounts.utils._dispatch_demo_seeding"),
            capture_logs() as logs,
        ):
            _run_post_registration(signup_user.id, organization_id=organization.id)

        captured = capsys.readouterr()
        combined = f"{captured.out}\n{captured.err}\n{logs}"
        assert recipient_email not in combined
        assert "ada.lovelace" not in combined
        assert "/auth/jwt/verify/" not in combined
        assert "Temporary Credentials" not in captured.out
        assert "<html" not in captured.out.lower()
        assert captured.out == ""
        assert not AuthToken.objects.filter(
            user=signup_user, auth_origin=PASSWORD_RESET_ORIGIN
        ).exists()

    @override_settings(EMAIL_BACKEND=CONSOLE_BACKEND)
    def test_invite_email_console_fallback_omits_invite_link_and_masks_recipient(
        self, organization, user, capsys
    ):
        invited_email = "grace.hopper@example.com"
        User.objects.create_user(
            email=invited_email,
            password="unused-invite-password",
            name="Grace Hopper",
            organization=organization,
            invited_by=user,
            is_active=False,
        )

        prepared = send_invite_email(
            invited_email, organization, user, prepare_only=True
        )
        assert prepared is not None

        with capture_logs() as logs:
            prepared.deliver()

        captured = capsys.readouterr()
        combined = f"{captured.out}\n{captured.err}\n{logs}"
        assert invited_email not in combined
        assert "grace.hopper" not in combined
        assert "/auth/jwt/invitation/accept/" not in combined
        assert "<html" not in captured.out.lower()
        assert "To: g***@example.com" in captured.out
        assert OMITTED_BODY_NOTICE in captured.out

    @override_settings(
        EMAIL_BACKEND=CONSOLE_BACKEND,
        FI_API_PUBLIC_URL="https://api.acme.test",
    )
    def test_notification_mail_console_fallback_omits_body_and_unsubscribe_url(
        self, organization, capsys
    ):
        recipient_email = "margaret.hamilton@example.com"
        User.objects.create_user(
            email=recipient_email,
            password="unused-notify-password",
            name="Margaret Hamilton",
            organization=organization,
        )

        with capture_logs() as logs:
            delivered = email_helper(
                "Integration Error: Langfuse",
                "integration_error.html",
                {
                    "connection_name": "secret-conn",
                    "platform": "Langfuse",
                    "error_message": "sensitive-detail-xyz",
                },
                [recipient_email],
                notification_category=email_unsubscribe.INTEGRATION_ERRORS,
            )

        assert delivered == 1
        captured = capsys.readouterr()
        combined = f"{captured.out}\n{captured.err}\n{logs}"
        assert recipient_email not in combined
        assert "margaret.hamilton" not in combined
        assert "sensitive-detail-xyz" not in combined
        assert "List-Unsubscribe" not in captured.out
        assert "?token=" not in captured.out
        assert "To: m***@example.com" in captured.out
        assert OMITTED_BODY_NOTICE in captured.out


@pytest.mark.unit
class TestConsoleFallbackTemplatesAndDelivery:
    @pytest.mark.parametrize(
        "template, context, forbidden_secret",
        [
            (
                "user_onboard.html",
                {
                    "first_name": "Katherine",
                    "generated_password": "OnboardSecret!1122",
                },
                "OnboardSecret!1122",
            ),
            (
                "send_credentials.html",
                {
                    "email": "katherine.johnson@example.com",
                    "password": "IssuedSecret!3344",
                },
                "IssuedSecret!3344",
            ),
            (
                "member_invite.html",
                {
                    "email": "katherine.johnson@example.com",
                    "password": "InviteSecret!5566",
                    "uid": "UID-9988",
                    "token": "INVITE-TOKEN-7766",
                },
                "INVITE-TOKEN-7766",
            ),
            (
                "reset_password.html",
                {"uid": "UID-RESET", "token": "RESET-TOKEN-9900"},
                "RESET-TOKEN-9900",
            ),
            (
                "verify_email.html",
                {"uid": "UID-VERIFY", "token": "VERIFY-TOKEN-1234"},
                "VERIFY-TOKEN-1234",
            ),
        ],
    )
    @override_settings(EMAIL_BACKEND=CONSOLE_BACKEND)
    def test_credential_and_token_templates_emit_no_secrets_or_full_address(
        self, template, context, forbidden_secret, capsys
    ):
        recipient = "katherine.johnson@example.com"

        email_helper("Account Notice", template, context, [recipient])

        captured = capsys.readouterr()
        combined = f"{captured.out}\n{captured.err}"
        assert forbidden_secret not in combined
        assert recipient not in combined
        assert "katherine.johnson" not in combined
        assert "To: k***@example.com" in captured.out
        assert OMITTED_BODY_NOTICE in captured.out

    @override_settings(EMAIL_BACKEND=CONSOLE_BACKEND)
    def test_subject_recipient_and_multiple_recipients_are_masked(self, capsys):
        email_helper(
            "Credentials for ada.lovelace@example.com",
            "user_onboard.html",
            {"first_name": "Ada", "generated_password": "MultiSecret!4455"},
            ["Ada Lovelace <ada.lovelace@example.com>", "bob.jones@acme.org"],
        )

        captured = capsys.readouterr()
        assert "MultiSecret!4455" not in captured.out
        assert "ada.lovelace@example.com" not in captured.out
        assert "Ada Lovelace" not in captured.out
        assert "bob.jones@acme.org" not in captured.out
        assert "Subject: Credentials for a***@example.com" in captured.out
        assert "a***@example.com" in captured.out
        assert "b***@acme.org" in captured.out
        assert OMITTED_BODY_NOTICE in captured.out

    @override_settings(EMAIL_BACKEND=LOCMEM_BACKEND)
    def test_explicit_console_connection_stream_redacts_message(self):
        stream = io.StringIO()
        connection = ConsoleEmailBackend(stream=stream)

        _send(
            "Welcome",
            "user_onboard.html",
            {
                "base_url": "https://app.example.test",
                "first_name": "Ada",
                "generated_password": "StreamSecret!7788",
            },
            ["ada.lovelace@example.com"],
            "Future AGI <noreply@localhost>",
            None,
            headers={"List-Unsubscribe": "<https://api.example.test/unsub?token=abc>"},
            connection=connection,
            text_footer="Unsubscribe: https://api.example.test/unsub?token=abc",
        )

        output = stream.getvalue()
        assert "StreamSecret!7788" not in output
        assert "ada.lovelace@example.com" not in output
        assert "List-Unsubscribe" not in output
        assert "token=abc" not in output
        assert "To: a***@example.com" in output
        assert OMITTED_BODY_NOTICE in output

    @pytest.mark.django_db
    @override_settings(EMAIL_BACKEND=LOCMEM_BACKEND)
    def test_non_console_backend_delivers_full_signup_email(self, organization):
        mail.outbox = []
        signup_user = User.objects.create_user(
            email="ada.lovelace@example.com",
            password=None,
            name="Ada Lovelace",
            organization=organization,
        )
        signup_user.set_unusable_password()
        signup_user.save(update_fields=["password"])

        send_signup_email(signup_user)

        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == ["ada.lovelace@example.com"]
        assert "/auth/jwt/verify/" in message.body
        html_body, mime_type = message.alternatives[0]
        assert mime_type == "text/html"
        assert "/auth/jwt/verify/" in html_body


@pytest.mark.unit
class TestRedactEmailAddress:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("ada.lovelace@example.com", "a***@example.com"),
            ("Ada Lovelace <ada.lovelace@example.com>", "a***@example.com"),
            ("a@example.com", "***@example.com"),
            ('"ada"@example.com', "***@example.com"),
            (".hidden@example.com", "***@example.com"),
            ("@example.com", "***@example.com"),
            ("not-an-address", "redacted@redacted.invalid"),
            ("", "redacted@redacted.invalid"),
            ("ada@", "redacted@redacted.invalid"),
            ("ada@bad<domain>", "redacted@redacted.invalid"),
        ],
    )
    def test_redacts_recipient_formats(self, raw, expected):
        assert redact_email_address(raw) == expected

    def test_console_backend_still_reports_delivery_not_configured(self):
        with override_settings(EMAIL_BACKEND=CONSOLE_BACKEND):
            assert email_delivery_configured() is False
