"""Tests for optional previous internal service secret verification during rotation."""

from __future__ import annotations

import logging

import pytest
from django.test import override_settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory

from simulate.authentication import InternalServiceAuthentication
from simulate.views.livekit_api import InternalAPIView


class _DummyInternalView(InternalAPIView):
    legacy_secret_setting = "VOICE_INTERNAL_LEGACY_SECRET"
    accepts_phone_resolution_secret = False
    call_token_scope = "url"


def _make_auth_request(token: str):
    factory = APIRequestFactory()
    return factory.post("/internal/test/", HTTP_AUTHORIZATION=f"Bearer {token}")


def test_matches_internal_api_secret_current_and_previous_behaviour():
    from tfc.utils.internal_secret import matches_internal_api_secret

    with override_settings(
        INTERNAL_API_SECRET="current-secret-val",
        INTERNAL_API_SECRET_PREVIOUS="",
    ):
        assert matches_internal_api_secret("current-secret-val") is True
        assert matches_internal_api_secret("old-secret-val") is False
        assert matches_internal_api_secret("") is False

    with override_settings(
        INTERNAL_API_SECRET="current-secret-val",
        INTERNAL_API_SECRET_PREVIOUS="old-secret-val",
    ):
        assert matches_internal_api_secret("current-secret-val") is True
        assert matches_internal_api_secret("old-secret-val") is True
        assert matches_internal_api_secret("wrong-secret-val") is False
        assert matches_internal_api_secret("") is False

    with override_settings(
        INTERNAL_API_SECRET="",
        INTERNAL_API_SECRET_PREVIOUS="old-secret-val",
    ):
        assert matches_internal_api_secret("old-secret-val") is False


def test_internal_service_authentication_accepts_previous_secret_only_when_set():
    auth = InternalServiceAuthentication()

    with override_settings(
        INTERNAL_API_SECRET="cur-svc-secret-1",
        INTERNAL_API_SECRET_PREVIOUS="",
    ):
        user, auth_val = auth.authenticate(_make_auth_request("cur-svc-secret-1"))
        assert user.is_authenticated and user.is_internal_service
        assert auth_val is None
        assert auth.authenticate(_make_auth_request("prev-svc-secret-1")) is None
        assert auth.authenticate(_make_auth_request("")) is None

    with override_settings(
        INTERNAL_API_SECRET="cur-svc-secret-1",
        INTERNAL_API_SECRET_PREVIOUS="prev-svc-secret-1",
    ):
        user_cur, auth_cur = auth.authenticate(_make_auth_request("cur-svc-secret-1"))
        assert user_cur.is_internal_service and auth_cur is None
        user_prev, auth_prev = auth.authenticate(
            _make_auth_request("prev-svc-secret-1")
        )
        assert user_prev.is_internal_service and auth_prev is None
        assert auth.authenticate(_make_auth_request("other-secret")) is None


def test_livekit_internal_auth_accepts_previous_secret_and_never_leaks_secrets(caplog):
    view = _DummyInternalView()
    cur_secret = "cur-lk-secret-xyz-99"
    prev_secret = "prev-lk-secret-abc-88"

    with (
        override_settings(
            VOICE_INTERNAL_LEGACY_SECRET=True,
            INTERNAL_API_SECRET=cur_secret,
            INTERNAL_API_SECRET_PREVIOUS="",
        ),
        caplog.at_level(logging.DEBUG),
    ):
        view.initial(view.initialize_request(_make_auth_request(cur_secret)))
        with pytest.raises(AuthenticationFailed) as exc_info:
            view.initial(view.initialize_request(_make_auth_request(prev_secret)))
        assert cur_secret not in str(exc_info.value)
        assert prev_secret not in str(exc_info.value)

    with (
        override_settings(
            VOICE_INTERNAL_LEGACY_SECRET=True,
            INTERNAL_API_SECRET=cur_secret,
            INTERNAL_API_SECRET_PREVIOUS=prev_secret,
        ),
        caplog.at_level(logging.DEBUG),
    ):
        view.initial(view.initialize_request(_make_auth_request(cur_secret)))
        view.initial(view.initialize_request(_make_auth_request(prev_secret)))
        with pytest.raises(AuthenticationFailed) as exc_info2:
            view.initial(
                view.initialize_request(_make_auth_request("definitely-invalid"))
            )
        assert cur_secret not in str(exc_info2.value)
        assert prev_secret not in str(exc_info2.value)

    log_blob = "\n".join(r.getMessage() for r in caplog.records)
    assert cur_secret not in log_blob
    assert prev_secret not in log_blob
