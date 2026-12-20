"""A bearer that cannot be decrypted is refused once, with one bounded event."""

import base64
import hashlib
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import decode_token


def _fernet():
    # Same key derivation as accounts.authentication.decrypt_message.
    secret_key = settings.SECRET_KEY
    if not isinstance(secret_key, bytes):
        secret_key = secret_key.encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret_key).digest()))


def _encrypted(payload: bytes) -> str:
    return _fernet().encrypt(payload).decode()


def _undecryptable_tokens():
    return [
        pytest.param(
            lambda: "not-a-fernet-token-value",
            "Invalid token encryption",
            "invalid_encryption",
            id="invalid_encryption",
        ),
        pytest.param(
            lambda: _encrypted(b"not json at all"),
            "Malformed token data",
            "malformed_data",
            id="malformed_data",
        ),
        pytest.param(
            lambda: _encrypted(b"[1, 2]"),
            "Invalid token format",
            "invalid_format",
            id="invalid_format",
        ),
    ]


def _logged_values(auth_logger):
    values = []
    for call in auth_logger.mock_calls:
        _name, args, kwargs = call
        values.extend(repr(arg) for arg in args)
        values.extend(repr(value) for value in kwargs.values())
    return values


@pytest.mark.parametrize("make_token, message, reason", _undecryptable_tokens())
def test_undecryptable_bearer_keeps_original_message(make_token, message, reason):
    token = make_token()
    with (
        patch("accounts.authentication.logger") as auth_logger,
        pytest.raises(AuthenticationFailed) as exc_info,
    ):
        decode_token(token)

    assert str(exc_info.value.detail) == message
    assert "Invalid Token parsed" not in str(exc_info.value.detail)
    auth_logger.warning.assert_called_once_with(
        "auth_bearer_undecryptable", reason=reason, transport="http"
    )


@pytest.mark.parametrize("make_token, message, reason", _undecryptable_tokens())
def test_undecryptable_bearer_logs_no_token_text(make_token, message, reason):
    token = make_token()
    with (
        patch("accounts.authentication.logger") as auth_logger,
        pytest.raises(AuthenticationFailed),
    ):
        decode_token(token, transport="websocket")

    auth_logger.warning.assert_called_once_with(
        "auth_bearer_undecryptable", reason=reason, transport="websocket"
    )
    for value in _logged_values(auth_logger):
        assert token not in value
        assert message not in value


def test_unexpected_error_still_becomes_authentication_failed():
    with (
        patch("accounts.authentication.logger") as auth_logger,
        patch(
            "accounts.authentication.decrypt_message",
            side_effect=RuntimeError("unexpected"),
        ),
        pytest.raises(AuthenticationFailed) as exc_info,
    ):
        decode_token("some-bearer-value")

    assert str(exc_info.value.detail).startswith("Invalid Token parsed:")
    assert isinstance(exc_info.value.__cause__, RuntimeError)
    auth_logger.warning.assert_called_once_with(
        "auth_bearer_unexpected_error", error_type="RuntimeError", transport="http"
    )


def test_http_authentication_refuses_without_a_traceback_or_second_prefix():
    from django.test import RequestFactory

    from accounts.authentication import APIKeyAuthentication

    request = RequestFactory().get(
        "/", HTTP_AUTHORIZATION="Bearer not-a-fernet-token-value"
    )
    with (
        patch("traceback.print_exc") as print_exc,
        patch("accounts.authentication.logger") as auth_logger,
    ):
        with pytest.raises(AuthenticationFailed) as raised:
            APIKeyAuthentication().authenticate(request)

    assert str(raised.value.detail) == "Invalid token encryption"
    print_exc.assert_not_called()
    auth_logger.warning.assert_called_once()
    assert auth_logger.warning.call_args.args == ("auth_bearer_undecryptable",)


@pytest.mark.django_db
def test_unexpected_error_in_decode_token_is_a_401_response():
    from rest_framework.permissions import IsAuthenticated
    from rest_framework.response import Response
    from rest_framework.test import APIRequestFactory
    from rest_framework.views import APIView

    from accounts.authentication import APIKeyAuthentication

    class _Protected(APIView):
        authentication_classes = [APIKeyAuthentication]
        permission_classes = [IsAuthenticated]

        def get(self, request):
            return Response({"ok": True})

    request = APIRequestFactory().get(
        "/", HTTP_AUTHORIZATION="Bearer some-bearer-value"
    )
    with patch(
        "accounts.authentication.decrypt_message",
        side_effect=RuntimeError("unexpected"),
    ):
        response = _Protected.as_view()(request)

    assert response.status_code == 401


def test_http_authentication_logs_an_unexpected_error_type():
    from django.test import RequestFactory

    from accounts.authentication import APIKeyAuthentication

    request = RequestFactory().get("/", HTTP_AUTHORIZATION="Bearer some-bearer-value")
    with (
        patch(
            "accounts.authentication.decode_token",
            side_effect=RuntimeError("unexpected"),
        ),
        patch("accounts.authentication.logger") as auth_logger,
        pytest.raises(AuthenticationFailed) as raised,
    ):
        APIKeyAuthentication().authenticate(request)

    assert str(raised.value.detail).startswith("Invalid Token parsed:")
    auth_logger.warning.assert_called_once_with(
        "auth_bearer_unexpected_error", error_type="RuntimeError"
    )
