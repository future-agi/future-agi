"""Tests for TOTP valid-window code reuse prevention and password reset mail bounds."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import patch

import pyotp
import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections
from django.test import override_settings
from django.utils import timezone
from rest_framework import status

from accounts.models.totp_device import UserTOTPDevice
from accounts.services.totp_service import (
    confirm_totp_device,
    create_totp_device,
    verify_totp_code,
)


@pytest.mark.django_db
class TestTotpValidWindowReuse:
    def test_code_cannot_be_reused_inside_valid_window_after_30s(self, user):
        cache.clear()
        _, _, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        base_time = timezone.now().replace(microsecond=0)
        # Align to the start of a 30s period so base_time + 35s is strictly in T+1
        # while base_time's code is still valid as T-1 under valid_window=1.
        aligned_epoch = int(base_time.timestamp()) - (int(base_time.timestamp()) % 30)
        t0 = datetime.fromtimestamp(aligned_epoch, tz=UTC)
        t1 = t0 + timedelta(seconds=35)

        with patch("accounts.services.totp_service.timezone.now", return_value=t0):
            assert confirm_totp_device(user, totp.at(t0)) is True
        device = UserTOTPDevice.objects.get(user=user, confirmed=True)
        assert device.last_used_at is None
        code_t0 = totp.at(t0)

        with patch("accounts.services.totp_service.timezone.now", return_value=t0):
            assert verify_totp_code(user, code_t0) is False

        # 35s later, last_used_at is >30s old and code_t0 still matches valid_window=1
        # as the previous step (T-1); it must still be rejected.
        with patch("accounts.services.totp_service.timezone.now", return_value=t1):
            assert verify_totp_code(user, code_t0) is False
            # A genuinely new code for the next step (T+1) is accepted.
            assert verify_totp_code(user, totp.at(t1)) is True

    def test_future_window_code_cannot_be_reused_when_clock_catches_up(self, user):
        cache.clear()
        _, _, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        base_time = timezone.now().replace(microsecond=0)
        aligned_epoch = int(base_time.timestamp()) - (int(base_time.timestamp()) % 30)
        t0 = datetime.fromtimestamp(aligned_epoch, tz=UTC)
        t1 = t0 + timedelta(seconds=35)

        with patch("accounts.services.totp_service.timezone.now", return_value=t0):
            assert confirm_totp_device(user, totp.at(t0)) is True
        code_t1 = totp.at(t1)

        # Accepted early via valid_window=1 (T+1).
        with patch("accounts.services.totp_service.timezone.now", return_value=t0):
            assert verify_totp_code(user, code_t1) is True

        # Clear last_used_at > 30s by advancing to t1: the same code_t1 and the
        # older code_t0 must both be rejected because step T+1 was already used.
        with patch("accounts.services.totp_service.timezone.now", return_value=t1):
            assert verify_totp_code(user, code_t1) is False
            assert verify_totp_code(user, totp.at(t0)) is False

        device = UserTOTPDevice.objects.get(user=user, confirmed=True)
        assert device.last_used_at == t0

    @pytest.mark.django_db(transaction=True)
    def test_parallel_confirmations_consume_one_step_once(self, user):
        cache.clear()
        _, _, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        base_time = timezone.now().replace(microsecond=0)
        aligned_epoch = int(base_time.timestamp()) - (int(base_time.timestamp()) % 30)
        t0 = datetime.fromtimestamp(aligned_epoch, tz=UTC)
        start = Barrier(2)

        def confirm():
            close_old_connections()
            try:
                start.wait(timeout=10)
                return confirm_totp_device(user, totp.at(t0))
            finally:
                close_old_connections()

        with patch("accounts.services.totp_service.timezone.now", return_value=t0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: confirm(), range(2)))

        assert sorted(results) == [False, True]

    def test_non_ascii_code_returns_false_without_raising(self, user):
        cache.clear()
        _, _, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        assert confirm_totp_device(user, totp.now()) is True
        assert verify_totp_code(user, "\u200b123456") is False
        assert verify_totp_code(user, "１２３４５６") is False


@pytest.mark.django_db
class TestPasswordResetMailBounds:
    def test_email_timeout_setting_is_bounded(self):
        timeout = getattr(settings, "EMAIL_TIMEOUT", None)
        assert isinstance(timeout, int)
        assert 1 <= timeout <= 30

    def test_initiate_password_reset_returns_uniform_response_on_mail_error(
        self, api_client, user
    ):
        from accounts.services import password_reset

        enqueued = []
        with (
            override_settings(DEBUG=False),
            patch("accounts.views.signup.is_oss", return_value=False),
            patch(
                "accounts.views.signup.oss_reset_link_in_response",
                return_value=False,
            ),
            patch.object(
                password_reset.send_password_reset_email,
                "apply_async",
                side_effect=lambda *, args, **options: enqueued.append(args),
            ),
        ):
            known_response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
            unknown_response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": "no-such-account@example.com"},
                format="json",
            )

        assert known_response.status_code == status.HTTP_200_OK
        assert unknown_response.status_code == status.HTTP_200_OK
        known_msg = known_response.data["result"]["message"]
        unknown_msg = unknown_response.data["result"]["message"]
        assert "you will receive an email" in known_msg
        assert "you will receive an email" in unknown_msg
        assert len(enqueued) == 2

        from tfc.temporal.drop_in import get_activity_by_name

        deliver = get_activity_by_name(password_reset.send_password_reset_email.name)[
            "func"
        ]
        with (
            patch(
                "accounts.services.password_reset.email_helper",
                side_effect=TimeoutError("smtp timed out"),
            ),
            patch("accounts.services.password_reset.logger") as mock_logger,
        ):
            with pytest.raises(password_reset.PasswordResetUnavailable):
                deliver(*enqueued[0])

        warnings = [
            call
            for call in mock_logger.warning.call_args_list
            if call.args and call.args[0] == "password_reset_email_failed"
        ]
        assert len(warnings) == 1
        assert warnings[0].kwargs == {"reason": "mail_provider"}
        assert user.email not in str(warnings[0])
