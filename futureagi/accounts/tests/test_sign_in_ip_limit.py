"""The per-IP sign-in limit counts only failed sign-ins.

A team behind one address can sign in as often as it needs; ten failed
sign-ins in an hour still block the address for an hour, and the message says
why. Sign-up keeps counting every attempt.
"""

import json
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory

from accounts.authentication import (
    MAX_LOGIN_ATTEMPTS_PER_HOUR,
    AuthMonitoringMiddleware,
)

ADDRESS = "203.0.113.40"


@pytest.fixture(autouse=True)
def hosted_mode_and_clean_cache():
    cache.clear()
    with patch("accounts.authentication.is_oss", return_value=False):
        yield
    cache.clear()


def _middleware(status):
    return AuthMonitoringMiddleware(lambda r: HttpResponse("done", status=status))


def _post(path="/accounts/token/"):
    request = RequestFactory().post(path, content_type="application/json")
    request.META["REMOTE_ADDR"] = ADDRESS
    return request


def _body(response):
    return json.loads(response.content)["result"]


@pytest.mark.unit
def test_successful_sign_ins_never_block_the_address():
    succeeding = _middleware(200)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR * 2):
        assert succeeding(_post()).status_code == 200
    assert cache.get(f"ip_requests_{ADDRESS}") is None
    assert cache.get(f"blocked_ip_{ADDRESS}") is None


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/accounts/token/", "/api/accounts/login/"])
def test_failed_sign_ins_block_after_the_budget_with_a_matching_message(path):
    failing = _middleware(400)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
        assert failing(_post(path)).status_code == 400

    refused = failing(_post(path))

    assert refused.status_code == 403
    body = _body(refused)
    assert body["error_code"] == "LOGIN_IP_RATE_LIMITED"
    assert body["error"] == "Too many failed sign-in attempts from this IP address"
    assert cache.get(f"blocked_ip_{ADDRESS}") is True
    blocked = _middleware(200)(_post(path))
    assert _body(blocked)["error_code"] == "LOGIN_IP_BLOCKED"
    assert "failed" not in _body(blocked)["error"]


@pytest.mark.unit
def test_successful_sign_ins_do_not_use_the_failure_budget():
    failing, succeeding = _middleware(400), _middleware(200)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR - 1):
        failing(_post())
    for _ in range(5):
        assert succeeding(_post()).status_code == 200

    assert failing(_post()).status_code == 400
    assert failing(_post()).status_code == 403


@pytest.mark.unit
def test_server_errors_are_not_counted_as_failed_sign_ins():
    erroring = _middleware(503)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR + 1):
        assert erroring(_post()).status_code == 503
    assert cache.get(f"ip_requests_{ADDRESS}") is None


@pytest.mark.unit
def test_sign_up_still_counts_every_attempt():
    succeeding = _middleware(200)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
        assert succeeding(_post("/accounts/signup/")).status_code == 200

    refused = succeeding(_post("/accounts/signup/"))

    assert refused.status_code == 403
    assert _body(refused)["error"] == "Too many sign-up attempts from this IP address"


@pytest.mark.unit
def test_an_unreachable_cache_while_recording_still_returns_the_response():
    from redis.exceptions import ConnectionError as RedisConnectionError

    failing = _middleware(400)
    with patch(
        "accounts.authentication.AuthMonitoringMiddleware._record_failed_sign_in",
        side_effect=RedisConnectionError("unreachable"),
    ):
        response = failing(_post())

    assert response.status_code == 400
