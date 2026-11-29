"""A reCAPTCHA v3 token passes only when Google says it is valid AND its score,
action and (when configured) hostname are what this request expects."""

from unittest.mock import MagicMock, patch

import pytest

from accounts.views.signup import verify_recaptcha

GOOD = {"success": True, "score": 0.9, "action": "login", "hostname": "app.example.com"}


def _verify(answer, action="login", **settings_overrides):
    response = MagicMock()
    response.json.return_value = answer
    response.raise_for_status.return_value = None
    with (
        patch("accounts.views.signup.RECAPTCHA_ENABLED", True),
        patch("accounts.views.signup.RECAPTCHA_SECRET_KEY", "secret"),
        patch("accounts.views.signup.requests.post", return_value=response),
        patch.multiple("django.conf.settings", create=True, **settings_overrides),
    ):
        return verify_recaptcha("client-token", action=action)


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
