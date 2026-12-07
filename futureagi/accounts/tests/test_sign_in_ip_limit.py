"""The per-IP sign-in limit counts only failed sign-ins, and holds under concurrency.

Each sign-in reserves a slot before the view runs and gets it back unless the
sign-in failed. A team behind one address can sign in as often as it needs;
ten failed sign-ins in the window block the address for an hour, concurrent
requests cannot overrun that, and the message says why. Sign-up keeps counting
every attempt.
"""

import json
import threading
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from accounts.authentication import (
    MAX_LOGIN_ATTEMPTS_PER_HOUR,
    AuthMonitoringMiddleware,
)

ADDRESS = "203.0.113.40"
FAILURES = f"sign_in_failures_{ADDRESS}"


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
    assert not cache.get(FAILURES)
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
def test_server_errors_are_refunded():
    erroring = _middleware(503)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR + 1):
        assert erroring(_post()).status_code == 503
    assert not cache.get(FAILURES)


@pytest.mark.unit
def test_requests_in_flight_together_cannot_exceed_the_budget():
    # No response has come back yet, so nothing has been refunded or recorded:
    # each request has only its reservation.
    middleware = _middleware(400)
    outcomes = [middleware._refuse_throttled(_post()) for _ in range(15)]

    admitted = [o for o in outcomes if o is None]
    assert len(admitted) == MAX_LOGIN_ATTEMPTS_PER_HOUR
    assert all(o.status_code == 403 for o in outcomes if o is not None)


@pytest.mark.unit
def test_a_concurrent_burst_of_failed_sign_ins_reaches_the_view_at_most_budget_times():
    reached = []
    lock = threading.Lock()
    release = threading.Event()

    def slow_failing_view(request):
        with lock:
            reached.append(1)
        release.wait(timeout=5)
        return HttpResponse("Invalid credentials", status=400)

    middleware = AuthMonitoringMiddleware(slow_failing_view)
    statuses = []
    threads = [
        threading.Thread(
            target=lambda: statuses.append(middleware(_post()).status_code)
        )
        for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR + 5)
    ]
    for thread in threads:
        thread.start()
    # Let every request take or be refused its slot before any view returns.
    for _ in range(100):
        with lock:
            if len(reached) + statuses.count(403) >= len(threads):
                break
        threading.Event().wait(0.02)
    release.set()
    for thread in threads:
        thread.join(timeout=10)

    assert len(reached) <= MAX_LOGIN_ATTEMPTS_PER_HOUR
    assert statuses.count(403) == len(threads) - len(reached)


@pytest.mark.unit
def test_sign_up_still_counts_every_attempt():
    succeeding = _middleware(200)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
        assert succeeding(_post("/accounts/signup/")).status_code == 200

    refused = succeeding(_post("/accounts/signup/"))

    assert refused.status_code == 403
    assert _body(refused)["error"] == "Too many sign-up attempts from this IP address"


@pytest.mark.unit
def test_an_unreachable_cache_while_refunding_still_returns_the_response():
    from redis.exceptions import ConnectionError as RedisConnectionError

    succeeding = _middleware(200)
    with patch(
        "accounts.authentication.AuthMonitoringMiddleware._refund",
        side_effect=RedisConnectionError("unreachable"),
    ):
        response = succeeding(_post())

    assert response.status_code == 200


@pytest.mark.unit
@override_settings(DJANGO_ADMIN_ENABLED=True, DJANGO_ADMIN_PATH="admin/")
def test_failed_admin_sign_ins_count_although_the_form_answers_200():
    # The admin re-renders its form with 200 on a wrong password.
    failing = _middleware(200)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
        assert failing(_post("/admin/login/")).status_code == 200

    refused = failing(_post("/admin/login/"))

    assert refused.status_code == 403
    assert _body(refused)["error_code"] == "LOGIN_IP_RATE_LIMITED"
    assert cache.get(f"blocked_ip_{ADDRESS}") is True


@pytest.mark.unit
@override_settings(DJANGO_ADMIN_ENABLED=True, DJANGO_ADMIN_PATH="admin/")
def test_successful_admin_sign_ins_redirect_and_are_refunded():
    succeeding = _middleware(302)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR * 2):
        assert succeeding(_post("/admin/login/")).status_code == 302
    assert not cache.get(FAILURES)
    assert cache.get(f"blocked_ip_{ADDRESS}") is None


@pytest.mark.unit
@override_settings(DJANGO_ADMIN_ENABLED=True, DJANGO_ADMIN_PATH="ops/staff/")
def test_failed_custom_admin_sign_in_counts():
    failing = _middleware(200)

    assert failing(_post("/ops/staff/login/")).status_code == 200
    assert cache.get(FAILURES) == 1
