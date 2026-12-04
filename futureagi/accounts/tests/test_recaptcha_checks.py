"""A reCAPTCHA v3 token passes only when Google says it is valid AND its score,
action and (when configured) hostname are what this request expects."""

from unittest.mock import MagicMock, patch

import pytest
import requests
from structlog.testing import capture_logs

from accounts.views.signup import (
    RecaptchaResult,
    verify_recaptcha,
    verify_recaptcha_result,
)

GOOD = {"success": True, "score": 0.9, "action": "login", "hostname": "app.example.com"}
TOKEN = "client-token"
SECRET = "sk-sentinel-123"


def _verify(answer, action="login", *, check=verify_recaptcha, **settings_overrides):
    response = MagicMock()
    response.json.return_value = answer
    response.raise_for_status.return_value = None
    with (
        patch("accounts.views.signup.RECAPTCHA_ENABLED", True),
        patch("accounts.views.signup.RECAPTCHA_SECRET_KEY", SECRET),
        patch("accounts.views.signup.requests.post", return_value=response),
        patch.multiple("django.conf.settings", create=True, **settings_overrides),
    ):
        return check(TOKEN, action=action)


def test_a_valid_human_token_for_the_right_action_passes():
    assert _verify(GOOD, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=()) is True


def test_an_invalid_token_fails():
    assert _verify({**GOOD, "success": False}, RECAPTCHA_MIN_SCORE=0.5) is False


@pytest.mark.parametrize("score", [0.1, 0.49, None, "0.9"])
def test_a_low_or_missing_score_fails(score):
    answer = {**GOOD, "score": score}
    if score is None:
        answer.pop("score")
    assert _verify(answer, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=()) is False


def test_the_minimum_score_is_configurable():
    answer = {**GOOD, "score": 0.3}
    assert _verify(answer, RECAPTCHA_MIN_SCORE=0.2, RECAPTCHA_HOSTNAMES=()) is True
    assert _verify(answer, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=()) is False


def test_sign_up_can_require_a_higher_score_than_login_and_refresh():
    answer = {**GOOD, "score": 0.3}
    limits = {
        "RECAPTCHA_MIN_SCORE": 0.1,
        "RECAPTCHA_SIGNUP_MIN_SCORE": 0.5,
        "RECAPTCHA_HOSTNAMES": (),
    }
    refresh = {**answer, "action": "refresh"}
    signup = {**answer, "action": "signup"}
    assert _verify(answer, **limits) is True
    assert _verify(refresh, action="refresh", **limits) is True
    assert _verify(signup, action="signup", **limits) is False
    assert _verify({**signup, "score": 0.7}, action="signup", **limits) is True


@pytest.mark.parametrize(
    ("issued", "expected"), [("signup", "login"), ("login", "refresh")]
)
def test_a_token_issued_for_another_action_fails(issued, expected):
    answer = {**GOOD, "action": issued}
    assert (
        _verify(
            answer, action=expected, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=()
        )
        is False
    )


def test_hostnames_are_checked_only_when_configured():
    other = {**GOOD, "hostname": "evil.example.net"}
    assert _verify(other, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=()) is True
    assert (
        _verify(
            other, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=("app.example.com",)
        )
        is False
    )
    assert (
        _verify(
            {**GOOD, "hostname": "App.Example.com"},
            RECAPTCHA_MIN_SCORE=0.5,
            RECAPTCHA_HOSTNAMES=("app.example.com",),
        )
        is True
    )


def _verify_logged(
    answer=GOOD,
    *,
    token=TOKEN,
    secret=SECRET,
    hostnames=(),
    post_error=None,
    status_error=None,
    json_error=None,
):
    """Run one verification and return (verdict, log records, requests.post)."""
    response = MagicMock()
    response.raise_for_status.side_effect = status_error
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = answer
    post = MagicMock(return_value=response, side_effect=post_error)
    with (
        patch("accounts.views.signup.RECAPTCHA_ENABLED", True),
        patch("accounts.views.signup.RECAPTCHA_SECRET_KEY", secret),
        patch("accounts.views.signup.requests.post", post),
        patch.multiple(
            "django.conf.settings",
            create=True,
            RECAPTCHA_MIN_SCORE=0.5,
            RECAPTCHA_HOSTNAMES=hostnames,
        ),
        capture_logs() as records,
    ):
        verdict = verify_recaptcha(token, action="login")
    return verdict, records, post


def _rejections(records):
    return [r for r in records if r["event"] == "recaptcha_rejected"]


def _without(answer, key):
    return {k: v for k, v in answer.items() if k != key}


REFUSALS = {
    "connection_error": (
        {"post_error": requests.ConnectionError("unreachable")},
        "verification_error",
    ),
    "timeout": ({"post_error": requests.Timeout("slow")}, "verification_error"),
    "unexpected_error": (
        {"post_error": RuntimeError("client failure")},
        "verification_error",
    ),
    "http_error": (
        {"status_error": requests.HTTPError("503 Server Error")},
        "verification_error",
    ),
    "non_json_body": (
        {"json_error": ValueError("Expecting value")},
        "verification_error",
    ),
    "list_body": ({"answer": ["success"]}, "verification_error"),
    "null_body": ({"answer": None}, "verification_error"),
    "success_false": (
        {"answer": {**GOOD, "success": False, "error-codes": ["timeout-or-duplicate"]}},
        "invalid",
    ),
    "success_missing": ({"answer": _without(GOOD, "success")}, "invalid"),
    "action_mismatch": ({"answer": {**GOOD, "action": "signup"}}, "action"),
    "action_missing": ({"answer": _without(GOOD, "action")}, "action"),
    "score_low": ({"answer": {**GOOD, "score": 0.1}}, "score"),
    "score_missing": ({"answer": _without(GOOD, "score")}, "score"),
    "hostname_other": (
        {
            "answer": {**GOOD, "hostname": "other.example.net"},
            "hostnames": ("app.example.com",),
        },
        "hostname",
    ),
    "hostname_missing": (
        {"answer": _without(GOOD, "hostname"), "hostnames": ("app.example.com",)},
        "hostname",
    ),
    "hostname_empty": (
        {"answer": {**GOOD, "hostname": ""}, "hostnames": ("app.example.com",)},
        "hostname",
    ),
}


@pytest.mark.parametrize(
    ("kwargs", "reason"), list(REFUSALS.values()), ids=list(REFUSALS)
)
def test_every_refusal_logs_one_reason_and_no_credentials(kwargs, reason):
    verdict, records, post = _verify_logged(**kwargs)

    assert verdict is False
    post.assert_called_once()
    assert [r["reason"] for r in _rejections(records)] == [reason]
    logged = repr(records)
    assert TOKEN not in logged
    assert SECRET not in logged


@pytest.mark.parametrize(
    "kwargs",
    [
        {"post_error": requests.ConnectionError("unreachable")},
        {"post_error": requests.Timeout("slow")},
        {"status_error": requests.HTTPError("503 Server Error")},
        {"json_error": ValueError("Expecting value")},
        {"answer": ["success"]},
        {"post_error": RuntimeError("client failure")},
    ],
    ids=[
        "connection_error",
        "timeout",
        "http_error",
        "non_json_body",
        "list_body",
        "unexpected_error",
    ],
)
def test_a_verification_error_fails_closed_at_error_level(kwargs):
    verdict, records, _ = _verify_logged(**kwargs)

    assert verdict is False
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "verification_error"
    assert rejection["log_level"] in {"error", "exception"}
    assert rejection.get("exc_info") is True


def test_an_invalid_token_logs_only_googles_error_codes():
    answer = {**GOOD, "success": False, "error-codes": ["invalid-input-response"]}

    verdict, records, _ = _verify_logged(answer)

    assert verdict is False
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "invalid"
    assert rejection["error_codes"] == ["invalid-input-response"]
    assert rejection["log_level"] == "warning"


@pytest.mark.parametrize("code", ["invalid-input-secret", "missing-input-secret"])
def test_a_rejected_secret_is_logged_at_error_level(code):
    answer = {"success": False, "error-codes": [code]}

    verdict, records, _ = _verify_logged(answer)

    assert verdict is False
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "invalid"
    assert rejection["error_codes"] == [code]
    assert rejection["log_level"] == "error"
    assert SECRET not in repr(records)


def test_a_missing_action_fails_when_one_is_expected():
    verdict, records, _ = _verify_logged(_without(GOOD, "action"))

    assert verdict is False
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "action"
    assert rejection["expected"] == "login"
    assert rejection["actual"] is None


@pytest.mark.parametrize("hostname", [None, ""])
def test_a_missing_hostname_fails_when_an_allowlist_is_set(hostname):
    answer = {**GOOD, "hostname": hostname}
    if hostname is None:
        answer.pop("hostname")

    verdict, records, _ = _verify_logged(answer, hostnames=("app.example.com",))

    assert verdict is False
    assert [r["reason"] for r in _rejections(records)] == ["hostname"]


def test_a_low_score_logs_the_score_and_the_minimum():
    verdict, records, _ = _verify_logged({**GOOD, "score": 0.2})

    assert verdict is False
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "score"
    assert rejection["score"] == 0.2
    assert rejection["minimum"] == 0.5


def test_a_missing_token_fails_without_calling_google():
    verdict, records, post = _verify_logged(token="")

    assert verdict is False
    post.assert_not_called()
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "missing_token"
    assert SECRET not in repr(records)


def test_a_missing_secret_fails_closed_at_error_level_without_calling_google():
    verdict, records, post = _verify_logged(secret="")

    assert verdict is False
    post.assert_not_called()
    (rejection,) = _rejections(records)
    assert rejection["reason"] == "missing_secret"
    assert rejection["log_level"] == "error"
    assert TOKEN not in repr(records)


def test_a_passing_token_logs_the_verdict_fields_and_no_rejection():
    verdict, records, post = _verify_logged(GOOD)

    assert verdict is True
    post.assert_called_once()
    assert _rejections(records) == []
    (checked,) = [r for r in records if r["event"] == "recaptcha_checked"]
    assert checked["log_level"] == "info"
    assert checked["success"] is True
    assert checked["action"] == "login"
    assert checked["score"] == 0.9
    assert checked["hostname"] == "app.example.com"
    logged = repr(records)
    assert TOKEN not in logged
    assert SECRET not in logged


def _result(answer, action="login"):
    return _verify(
        answer,
        action,
        check=verify_recaptcha_result,
        RECAPTCHA_MIN_SCORE=0.5,
        RECAPTCHA_HOSTNAMES=(),
    )


def test_the_result_of_a_passing_token_carries_its_score():
    result = _result({**GOOD, "score": 0.7})

    assert result == RecaptchaResult(ok=True, score=0.7, reason=None)
    assert bool(result) is True


def test_an_integer_score_is_reported_as_a_float():
    result = _result({**GOOD, "score": 1})

    assert result.ok is True
    assert result.score == 1.0
    assert isinstance(result.score, float)


@pytest.mark.parametrize(
    ("answer", "reason", "score"),
    [
        ({**GOOD, "score": 0.2}, "score", 0.2),
        ({**GOOD, "action": "signup"}, "action", 0.9),
        ({**GOOD, "success": False}, "invalid", 0.9),
        ({**GOOD, "score": "0.9"}, "score", None),
        (_without(GOOD, "score"), "score", None),
    ],
    ids=["low_score", "other_action", "invalid", "text_score", "no_score"],
)
def test_the_result_of_a_refused_token_names_the_reason_and_keeps_the_score(
    answer, reason, score
):
    result = _result(answer)

    assert result.ok is False
    assert bool(result) is False
    assert result.reason == reason
    assert result.score == score


def test_the_result_of_an_unreachable_google_has_no_score():
    with (
        patch("accounts.views.signup.RECAPTCHA_ENABLED", True),
        patch("accounts.views.signup.RECAPTCHA_SECRET_KEY", SECRET),
        patch(
            "accounts.views.signup.requests.post",
            side_effect=requests.ConnectionError("unreachable"),
        ),
    ):
        result = verify_recaptcha_result(TOKEN, action="login")

    assert result == RecaptchaResult(ok=False, score=None, reason="verification_error")


def test_the_result_when_disabled_passes_without_a_score():
    with patch("accounts.views.signup.RECAPTCHA_ENABLED", False):
        result = verify_recaptcha_result("")

    assert result == RecaptchaResult(ok=True, score=None, reason="disabled")


@pytest.mark.parametrize(
    "answer",
    [
        GOOD,
        {**GOOD, "score": 0.2},
        {**GOOD, "success": False},
        {**GOOD, "action": "signup"},
    ],
    ids=["pass", "low_score", "invalid", "other_action"],
)
def test_the_bool_check_still_returns_a_bool_matching_the_result(answer):
    verdict = _verify(answer, RECAPTCHA_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=())

    assert type(verdict) is bool
    assert verdict is _result(answer).ok
