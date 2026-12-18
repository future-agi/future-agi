"""Tests for 2FA challenge audit logging, challenge-stage lockout, and key revocation markers."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.http import JsonResponse
from django.test import RequestFactory

from accounts.authentication import AuthMonitoringMiddleware
from accounts.key_cache import (
    FI_AUTH_REVOKE_CHANNEL,
    FI_AUTH_REVOKE_KEY_PREFIX,
    FI_AUTH_REVOKE_TTL_SECONDS,
    publish_key_revocation,
)
from accounts.services import auth_security_rate
from accounts.services.two_factor_challenge import (
    MAX_ATTEMPTS,
    create_challenge,
    hashed_user_id,
    log_challenge_outcome,
    validate_challenge,
)


def test_2fa_challenge_logs_pseudonymous_ref_without_secrets():
    cache.clear()
    user = SimpleNamespace(id="user-synthetic-42", email="secret-user@example.com")
    expected_hash = hashed_user_id(user.id)

    with patch("accounts.services.two_factor_challenge.logger") as mock_logger:
        cid = create_challenge(user, ["totp"])
        mock_logger.info.assert_any_call(
            "2fa_challenge_event",
            outcome="issued",
            user_id_hash=expected_hash,
            methods=["totp"],
        )

        log_challenge_outcome("passed", user.id, method="totp")
        mock_logger.info.assert_any_call(
            "2fa_challenge_event",
            outcome="passed",
            user_id_hash=expected_hash,
            method="totp",
        )

        log_challenge_outcome("failed", user.id, method="totp")
        mock_logger.info.assert_any_call(
            "2fa_challenge_event",
            outcome="failed",
            user_id_hash=expected_hash,
            method="totp",
        )

        # Missing/expired challenge
        assert validate_challenge("missing-challenge-id") is None
        mock_logger.info.assert_any_call(
            "2fa_challenge_event",
            outcome="expired",
            user_id_hash="",
        )

        # Exhaust attempts -> rate_limited
        for _ in range(MAX_ATTEMPTS):
            assert validate_challenge(cid) is not None
        assert validate_challenge(cid) is None
        mock_logger.warning.assert_any_call(
            "2fa_challenge_event",
            outcome="rate_limited",
            user_id_hash=expected_hash,
        )

        # Ensure no 2fa_challenge_event call leaked email or challenge id
        for call in list(mock_logger.info.call_args_list) + list(
            mock_logger.warning.call_args_list
        ):
            if call.args and call.args[0] == "2fa_challenge_event":
                serialized = repr(call.kwargs)
                assert "secret-user@example.com" not in serialized
                assert cid not in serialized


def test_sign_in_failed_excludes_pre_auth_validation_and_counts_challenge_stage():
    rf = RequestFactory()

    # Pre-auth validation error is excluded
    req_invalid = rf.post("/accounts/token/")
    req_invalid._pre_auth_validation_error = True
    resp_400 = JsonResponse({"status": False}, status=400)
    assert AuthMonitoringMiddleware._sign_in_failed(req_invalid, resp_400) is False

    # Normal 401/400 without pre-auth validation flag is counted
    req_bad_pw = rf.post("/accounts/token/")
    resp_401 = JsonResponse({"status": False}, status=401)
    assert AuthMonitoringMiddleware._sign_in_failed(req_bad_pw, resp_401) is True

    # Challenge-stage 200 with requires_2fa=True is counted
    req_2fa = rf.post("/accounts/token/")
    resp_2fa = SimpleNamespace(status_code=200, data={"requires_2fa": True})
    assert AuthMonitoringMiddleware._sign_in_failed(req_2fa, resp_2fa) is True


def test_admit_releases_pre_auth_validation_400_and_keeps_challenge_stage_count():
    rf = RequestFactory()
    fake_res = MagicMock()

    with (
        patch.object(auth_security_rate, "_flag", return_value=True),
        patch.object(auth_security_rate, "_reserve", return_value=(fake_res, 0)),
        patch.object(auth_security_rate, "_release") as mock_release,
    ):
        # Pre-auth validation 400 releases reservation
        req1 = rf.post("/accounts/signup/", data="{}", content_type="application/json")

        def view_validation_err(r):
            r._pre_auth_validation_error = True
            return JsonResponse({"status": False}, status=400)

        auth_security_rate.admit(req1, "signup", view_validation_err)
        mock_release.assert_called_once_with(fake_res, "signup")
        mock_release.reset_mock()

        # Challenge-stage 200 keeps reservation (does not release)
        req2 = rf.post("/accounts/token/", data="{}", content_type="application/json")

        def view_challenge(r):
            resp = JsonResponse({"requires_2fa": True}, status=200)
            resp.data = {"requires_2fa": True}
            return resp

        auth_security_rate.admit(req2, "signin", view_challenge)
        mock_release.assert_not_called()

        # Normal 200 signin releases reservation
        req3 = rf.post("/accounts/token/", data="{}", content_type="application/json")

        def view_ok(r):
            resp = JsonResponse({"access": "tok"}, status=200)
            resp.data = {"access": "tok"}
            return resp

        auth_security_rate.admit(req3, "signin", view_ok)
        mock_release.assert_called_once_with(fake_res, "signin")


def test_2fa_verify_routes_are_admitted_under_signin_budget():
    for path in (
        "/accounts/2fa/verify/totp/",
        "/accounts/2fa/verify/recovery/",
        "/accounts/2fa/verify/passkey/",
    ):
        assert auth_security_rate.admission_route(path) == "2fa-verify"
    assert auth_security_rate._GROUPS["2fa-verify"] == "signin"


def test_publish_key_revocation_sets_durable_marker_and_publishes():
    import hashlib

    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.connection_pool.connection_kwargs = {}

    with patch("accounts.key_cache.redis.Redis.from_url", return_value=fake_conn):
        publish_key_revocation("ak-1", "sk-1")

    pipe = fake_conn.pipeline.return_value
    set_calls = list(fake_conn.set.call_args_list) + list(pipe.set.call_args_list)
    pub_calls = list(fake_conn.publish.call_args_list) + list(
        pipe.publish.call_args_list
    )
    expected_api = f"apikey:{hashlib.sha256(b'ak-1').hexdigest()}"
    expected_pair = hashlib.sha256(b"ak-1:sk-1").hexdigest()
    assert {c.args[0] for c in set_calls} == {
        f"{FI_AUTH_REVOKE_KEY_PREFIX}{expected_api}",
        f"{FI_AUTH_REVOKE_KEY_PREFIX}{expected_pair}",
    }
    assert all(c.kwargs.get("ex") == FI_AUTH_REVOKE_TTL_SECONDS for c in set_calls)
    assert {tuple(c.args) for c in pub_calls} == {
        (FI_AUTH_REVOKE_CHANNEL, expected_api),
        (FI_AUTH_REVOKE_CHANNEL, expected_pair),
    }

    fake_conn.reset_mock()
    pipe.reset_mock()
    with patch("accounts.key_cache.redis.Redis.from_url", return_value=fake_conn):
        publish_key_revocation("ak-2", None)
    expected_api2 = f"apikey:{hashlib.sha256(b'ak-2').hexdigest()}"
    fake_conn.set.assert_called_once()
    assert (
        fake_conn.set.call_args.args[0] == f"{FI_AUTH_REVOKE_KEY_PREFIX}{expected_api2}"
    )
    fake_conn.publish.assert_called_once_with(FI_AUTH_REVOKE_CHANNEL, expected_api2)
