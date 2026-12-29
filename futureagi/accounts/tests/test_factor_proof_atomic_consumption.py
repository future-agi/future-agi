"""Regression tests for atomic factor-proof consumption and passkey payload validation."""

import json
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from accounts.models.recovery_code import RecoveryCode
from accounts.services.recovery_service import (
    generate_recovery_codes,
    verify_recovery_code,
)
from accounts.services.two_factor_challenge import create_challenge
from accounts.tests.test_webauthn_input import credential_envelope


@pytest.mark.django_db
class TestRecoveryCodeAtomicConsumption:
    def test_concurrent_claim_cannot_consume_same_recovery_code_twice(self, user):
        codes = generate_recovery_codes(user, count=2)
        target = codes[0]

        original_check = __import__(
            "accounts.services.recovery_service", fromlist=["check_password"]
        ).check_password

        def racing_check(raw_code, encoded):
            matched = original_check(raw_code, encoded)
            if matched:
                # Simulate another request consuming the row before our UPDATE lands.
                RecoveryCode.objects.filter(user=user, code_hash=encoded).update(
                    is_used=True
                )
            return matched

        with patch(
            "accounts.services.recovery_service.check_password",
            side_effect=racing_check,
        ):
            assert verify_recovery_code(user, target) is False


@pytest.mark.django_db
class TestPasskeyAtomicChallengeAndPayloadValidation:
    def test_passkey_auth_verify_consumes_challenge_even_on_failed_verification(
        self, api_client
    ):
        session_id = "auth-fail-consumes-once"
        challenge_key = f"webauthn_auth_challenge:{session_id}"
        cache.set(
            challenge_key,
            json.dumps({"challenge": "dGVzdC1jaGFsbGVuZ2U", "user_id": None}),
            timeout=120,
        )

        with patch(
            "accounts.views.webauthn_views.verify_authentication",
            side_effect=ValueError("invalid assertion"),
        ):
            response = api_client.post(
                "/accounts/passkey/authenticate/verify/",
                {"session_id": session_id, "credential": credential_envelope()},
                format="json",
            )

        assert response.status_code == 400
        assert cache.get(challenge_key) is None

    def test_passkey_auth_verify_rejects_losing_concurrent_request(self, api_client):
        session_id = "auth-race-loser"
        challenge_key = f"webauthn_auth_challenge:{session_id}"
        cache.set(
            challenge_key,
            json.dumps({"challenge": "dGVzdC1jaGFsbGVuZ2U", "user_id": None}),
            timeout=120,
        )

        with (
            patch(
                "accounts.views.webauthn_views.cache.delete", return_value=False
            ) as mock_delete,
            patch("accounts.views.webauthn_views.verify_authentication") as mock_verify,
        ):
            response = api_client.post(
                "/accounts/passkey/authenticate/verify/",
                {"session_id": session_id, "credential": credential_envelope()},
                format="json",
            )

        assert response.status_code == 400
        mock_delete.assert_called_once_with(challenge_key)
        mock_verify.assert_not_called()

    @pytest.mark.parametrize("raw_credential", ["[]", "123", "true"])
    def test_passkey_auth_verify_rejects_non_object_json_credential(
        self, api_client, raw_credential
    ):
        response = api_client.post(
            "/accounts/passkey/authenticate/verify/",
            {"session_id": "any-session", "credential": raw_credential},
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.parametrize("raw_credential", ["[]", "123"])
    def test_passkey_register_verify_rejects_non_object_json_credential(
        self, signed_in_client, user, raw_credential
    ):
        challenge_key = f"webauthn_reg_challenge:{user.id}"
        cache.set(challenge_key, "dGVzdC1jaGFsbGVuZ2U", timeout=120)

        with patch("accounts.views.webauthn_views.verify_registration") as mock_reg:
            response = signed_in_client.post(
                "/accounts/passkey/register/verify/",
                {"credential": raw_credential, "name": "My Key"},
                format="json",
            )

        assert response.status_code == 400
        mock_reg.assert_not_called()

    def test_passkey_register_verify_consumes_challenge_atomically(
        self, signed_in_client, user
    ):
        challenge_key = f"webauthn_reg_challenge:{user.id}"
        cache.set(challenge_key, "dGVzdC1jaGFsbGVuZ2U", timeout=120)

        with (
            patch(
                "accounts.views.webauthn_views.cache.delete", return_value=False
            ) as mock_delete,
            patch("accounts.views.webauthn_views.verify_registration") as mock_reg,
        ):
            response = signed_in_client.post(
                "/accounts/passkey/register/verify/",
                {
                    "credential": credential_envelope(registration=True),
                    "name": "My Key",
                },
                format="json",
            )

        assert response.status_code == 400
        mock_delete.assert_called_once_with(challenge_key)
        mock_reg.assert_not_called()

    def test_two_factor_passkey_rejects_challenge_bound_to_other_user(
        self, api_client, user
    ):
        challenge_id = create_challenge(user, ["passkey"])
        session_id = "bound-other-user"
        challenge_key = f"webauthn_auth_challenge:{session_id}"
        cache.set(
            challenge_key,
            json.dumps(
                {
                    "challenge": "dGVzdC1jaGFsbGVuZ2U",
                    "user_id": "00000000-0000-0000-0000-000000000099",
                }
            ),
            timeout=120,
        )

        with patch(
            "accounts.views.two_factor_views.verify_authentication"
        ) as mock_verify:
            response = api_client.post(
                "/accounts/2fa/verify/passkey/",
                {
                    "challenge_token": challenge_id,
                    "session_id": session_id,
                    "credential": credential_envelope(),
                },
                format="json",
            )

        assert response.status_code == 400
        mock_verify.assert_not_called()
        assert cache.get(challenge_key) is None

    def test_two_factor_passkey_rejects_losing_concurrent_request(
        self, api_client, user
    ):
        challenge_id = create_challenge(user, ["passkey"])
        session_id = "2fa-race-loser"
        challenge_key = f"webauthn_auth_challenge:{session_id}"
        cache.set(
            challenge_key,
            json.dumps({"challenge": "dGVzdC1jaGFsbGVuZ2U", "user_id": str(user.id)}),
            timeout=120,
        )

        with (
            patch(
                "accounts.views.two_factor_views.cache.delete", return_value=False
            ) as mock_delete,
            patch(
                "accounts.views.two_factor_views.verify_authentication",
                return_value=(user, MagicMock()),
            ) as mock_verify,
        ):
            response = api_client.post(
                "/accounts/2fa/verify/passkey/",
                {
                    "challenge_token": challenge_id,
                    "session_id": session_id,
                    "credential": credential_envelope(),
                },
                format="json",
            )

        assert response.status_code == 400
        mock_delete.assert_called_once_with(challenge_key)
        mock_verify.assert_not_called()

    def test_two_factor_passkey_rejects_non_object_json_credential(
        self, api_client, user
    ):
        challenge_id = create_challenge(user, ["passkey"])
        response = api_client.post(
            "/accounts/2fa/verify/passkey/",
            {
                "challenge_token": challenge_id,
                "session_id": "any-session",
                "credential": "[]",
            },
            format="json",
        )
        assert response.status_code == 400
