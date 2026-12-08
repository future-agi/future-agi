"""Admission reserves work before dispatch and refunds only that request."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.http import HttpResponse
from django.test import RequestFactory

from accounts.authentication import (
    MAX_LOGIN_ATTEMPTS_PER_HOUR,
    AuthMonitoringMiddleware,
)
from accounts.services.auth_security_rate import record_login_failure

ADDRESS = "203.0.113.40"


@pytest.fixture(autouse=True)
def isolated_cache(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": uuid4().hex,
        }
    }
    settings.TESTING = True
    settings.AUTH_SECURITY_RATE_LIMIT_ENABLED = True
    settings.AUTH_SECURITY_PAIR_LIMIT = 2
    settings.AUTH_SECURITY_IP_LIMIT = 3
    settings.AUTH_SECURITY_WINDOW_SECONDS = 3600
    with patch("accounts.authentication.is_oss", return_value=False):
        yield


def _middleware(status):
    return AuthMonitoringMiddleware(lambda r: HttpResponse(status=status))


def _post(path="/accounts/token/", email="example@example.test", peer=ADDRESS):
    return RequestFactory().post(
        path,
        data={"email": email},
        content_type="application/json",
        REMOTE_ADDR=peer,
    )


@pytest.mark.parametrize("path", ["/accounts/login/", "/api/accounts/token/refresh/"])
@pytest.mark.parametrize("status", [200, 503])
def test_successes_and_service_errors_release_their_slots(path, status):
    middleware = _middleware(status)
    for _ in range(6):
        assert middleware(_post(path)).status_code == status


def test_view_exception_releases_slot(settings):
    settings.AUTH_SECURITY_IP_LIMIT = 1

    def unavailable(request):
        raise RuntimeError("temporary failure")

    with pytest.raises(RuntimeError):
        AuthMonitoringMiddleware(unavailable)(_post())
    assert _middleware(200)(_post()).status_code == 200


def test_limits_share_the_peer_and_normalize_pair_identity():
    failed = _middleware(400)
    assert failed(_post(email="one@example.test")).status_code == 400
    assert failed(_post(email=" ONE@EXAMPLE.TEST ")).status_code == 400
    assert failed(_post(email="one@example.test")).status_code == 429
    assert failed(_post(email="two@example.test")).status_code == 400
    assert failed(_post("/accounts/signup/")).status_code == 429
    assert failed(_post(peer="203.0.113.41")).status_code == 400


@pytest.mark.parametrize("shared", [False, True], ids=["local", "redis"])
def test_parallel_requests_share_one_budget(shared, settings):
    if shared:
        url = os.getenv("AUTH_RATE_TEST_REDIS_URL")
        if not url:
            pytest.skip("requires a disposable admission-test Redis")
        settings.CACHES = {
            "default": {
                "BACKEND": "django.core.cache.backends.redis.RedisCache",
                "LOCATION": url,
                "KEY_PREFIX": uuid4().hex,
            }
        }
    settings.AUTH_SECURITY_PAIR_LIMIT = 16
    settings.MAX_LOGIN_ATTEMPTS = 2
    start = Barrier(8)

    def reserve(_):
        start.wait(timeout=10)
        return _middleware(400)(_post()).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(reserve, range(8)))
    assert sorted(statuses) == [400] * 2 + [429] * 6


def test_parallel_failures_get_distinct_counts():
    start = Barrier(8)

    def record(_):
        start.wait(timeout=10)
        return record_login_failure("case@example.test", ADDRESS)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(record, range(8))) == list(range(1, 9))


def test_unlisted_proxy_does_not_change_the_admission_peer(settings):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    settings.AUTH_SECURITY_IP_LIMIT = 1
    middleware = _middleware(200)
    for forwarded, expected in [("192.0.2.1", 200), ("192.0.2.2", 429)]:
        request = _post("/accounts/signup/")
        request.META["HTTP_X_FORWARDED_FOR"] = forwarded
        assert middleware(request).status_code == expected


def test_local_cache_needs_explicit_single_worker_mode(settings):
    settings.TESTING = False
    settings.AUTH_SECURITY_ALLOW_LOCAL_FALLBACK = False
    response = _middleware(200)(_post())
    assert response.status_code == 503
    assert response["Retry-After"] == "2"


def test_account_body_limit_precedes_dispatch():
    request = RequestFactory().post(
        "/accounts/login/", data=b" " * 65537, content_type="application/json"
    )
    assert _middleware(200)(request).status_code == 413


def test_failed_sign_up_stays_counted_but_other_methods_do_not_spend_slots():
    failed = _middleware(400)
    for _ in range(5):
        assert failed(RequestFactory().get("/accounts/signup/")).status_code == 400
    for _ in range(2):
        assert failed(_post("/accounts/signup/")).status_code == 400
    assert failed(_post("/accounts/signup/")).status_code == 429


def test_failed_admin_sign_ins_count_although_the_form_answers_200():
    failing = _middleware(200)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
        assert failing(_post("/admin/login/")).status_code == 200
    refused = failing(_post("/admin/login/"))
    assert refused.status_code == 403
    result = json.loads(refused.content)["result"]
    assert result["error_code"] == "LOGIN_IP_RATE_LIMITED"


def test_successful_admin_sign_ins_redirect_and_are_refunded():
    succeeding = _middleware(302)
    for _ in range(MAX_LOGIN_ATTEMPTS_PER_HOUR * 2):
        assert succeeding(_post("/admin/login/")).status_code == 302
