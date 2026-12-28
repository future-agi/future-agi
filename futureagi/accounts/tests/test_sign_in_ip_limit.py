"""Admission reserves work before dispatch and refunds only that request."""

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import redis
from django.http import HttpResponse
from django.test import RequestFactory
from redis.exceptions import ConnectionError as RedisConnectionError
from structlog.testing import capture_logs

from accounts.authentication import (
    MAX_LOGIN_ATTEMPTS_PER_HOUR,
    AuthMonitoringMiddleware,
)
from accounts.services import auth_security_rate as admission
from accounts.services.signin_unlock import (
    consume_signin_unlock_token,
    issue_signin_unlock_token,
)

SIGNIN_UNLOCK = "/accounts/signin-unlock/redeem/"
ADDRESS = "203.0.113.40"
# Without listed proxies a private connection address is an unlisted proxy in
# front of many clients; a routable one is a client of its own.
UNLISTED_PROXY = "10.0.0.40"
# A proxy range that lists none of the peers below, so each is keyed on its
# own address and the peer budget applies.
PROXIES = "198.51.100.0/24"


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
    settings.AUTH_TRUSTED_PROXY_CIDRS = PROXIES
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


def _form(path, body, peer=ADDRESS):
    """A form post, as the marketplace verify routes receive them."""
    return RequestFactory().post(
        path,
        data=body,
        content_type="application/x-www-form-urlencoded",
        REMOTE_ADDR=peer,
    )


def _use_test_redis(settings):
    """Point the default cache at a reachable Redis, so admission runs its
    scripts there, or skip when none is reachable. The key prefix is new for
    each test, and every admission key is made with it."""
    url = os.getenv("AUTH_RATE_TEST_REDIS_URL") or os.getenv("REDIS_URL")
    if not url:
        pytest.skip("requires a Redis for the admission scripts")
    try:
        client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        client.ping()
    except (redis.RedisError, OSError) as exc:  # pragma: no cover - environment
        pytest.skip(f"Redis unavailable: {type(exc).__name__}")
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": url,
            "KEY_PREFIX": uuid4().hex,
        }
    }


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
    assert failed(_post(email="three@example.test")).status_code == 429
    # Sign-up spends a peer budget of its own.
    assert failed(_post("/accounts/signup/")).status_code == 400
    assert failed(_post(peer="203.0.113.41")).status_code == 400


def test_pair_identity_keeps_sharp_s_and_ss_apart():
    failed = _middleware(400)
    assert failed(_post(email="one@straße.test")).status_code == 400
    assert failed(_post(email="one@strasse.test")).status_code == 400
    # Each address has its own pair budget of two, so this one is still let in.
    assert failed(_post(email="one@straße.test")).status_code == 400


@pytest.mark.parametrize("shared", [False, True], ids=["local", "redis"])
def test_parallel_requests_share_one_budget(shared, settings):
    if shared:
        _use_test_redis(settings)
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
        return admission.record_login_failure("case@example.test", ADDRESS)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(record, range(8))) == list(range(1, 9))


@pytest.mark.parametrize("shared", [False, True], ids=["local", "redis"])
def test_parallel_account_reservations_admit_only_the_account_limit(shared, settings):
    """Eight reservations for one email at once: the first three counts are
    handed out, the others are refused and given back."""
    if shared:
        _use_test_redis(settings)
    settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 3
    email = "case@example.test"
    start = Barrier(8)

    def reserve(_):
        start.wait(timeout=10)
        return admission.reserve_account_attempt(email)

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(reserve, range(8)))
    assert sorted(count for count in counts if count is not None) == [1, 2, 3]
    assert counts.count(None) == 5
    key = admission.account_attempt_keys(email)[0]
    assert admission.cache.get(key) == 3
    admission.release_account_attempt(email)
    assert admission.reserve_account_attempt(email) == 3


def test_a_failed_account_give_back_is_logged_and_raises_nothing():
    with patch.object(admission, "cache") as store, capture_logs() as logs:
        store.decr.side_effect = RedisConnectionError("store unavailable")
        admission.release_account_attempt("case@example.test")
    failed = [e for e in logs if e["event"] == "login_account_release_failed"]
    assert [e["error_type"] for e in failed] == ["ConnectionError"]
    assert "example.test" not in str(logs)


def test_unlisted_proxy_does_not_change_the_admission_peer(settings):
    # Unset: the peer budget is skipped, and the peer and identity budget (two)
    # still keys on the connection, whatever the header says.
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    middleware = _middleware(200)
    for forwarded, expected in [
        ("192.0.2.1", 200),
        ("192.0.2.2", 200),
        ("192.0.2.3", 429),
    ]:
        request = _post("/accounts/signup/")
        request.META["HTTP_X_FORWARDED_FOR"] = forwarded
        assert middleware(request).status_code == expected


def test_without_listed_proxies_one_address_cannot_lock_out_other_accounts(
    settings, monkeypatch
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    monkeypatch.setattr(admission, "_PEER_BUDGET_LOGGED", Event())
    failed = _middleware(400)
    with capture_logs() as logs:
        for n in range(10):
            assert (
                failed(
                    _post(email=f"user{n}@example.test", peer=UNLISTED_PROXY)
                ).status_code
                == 400
            )
        other = failed(
            _post("/accounts/signup/", email="other@example.test", peer=UNLISTED_PROXY)
        )
    assert other.status_code == 400
    skipped = [e for e in logs if e["event"] == "auth_admission_peer_budget_skipped"]
    assert skipped == [
        {
            "event": "auth_admission_peer_budget_skipped",
            "setting": "AUTH_TRUSTED_PROXY_CIDRS",
            "reason": "setting_unset",
            "log_level": "warning",
        }
    ]
    assert ADDRESS not in str(logs)
    assert "example.test" not in str(logs)


def test_listed_proxies_apply_the_peer_budget():
    failed = _middleware(400)
    for n in range(3):
        assert failed(_post(email=f"user{n}@example.test")).status_code == 400
    refused = failed(_post("/accounts/login/", email="other@example.test"))
    assert refused.status_code == 429


def test_local_cache_needs_explicit_single_worker_mode(settings):
    settings.TESTING = False
    settings.AUTH_SECURITY_ALLOW_LOCAL_FALLBACK = False
    with capture_logs() as logs:
        response = _middleware(200)(_post())
    assert response.status_code == 503
    assert response["Retry-After"] == "2"
    unavailable = [e for e in logs if e["event"] == "auth_admission_unavailable"]
    assert len(unavailable) == 1
    assert unavailable[0]["error_type"] == "ValueError"


class _ScriptRedis:
    """Emulates the admission scripts in Python, with dicts as sorted sets."""

    def __init__(self):
        self.sets = {}
        self.calls = []
        self.now = 1000.0
        self.release_error = None

    def eval(self, script, numkeys, *args):
        keys, argv = args[:numkeys], args[numkeys:]
        self.calls.append((script, numkeys, keys))
        if script == admission._CLEAR:
            for key in keys:
                self.sets.pop(key, None)
            return 1
        if script == admission._RELEASE:
            if self.release_error is not None:
                raise self.release_error
            for key in keys:
                self.sets.get(key, {}).pop(argv[0], None)
            return 1
        assert script == admission._RESERVE
        window, member, wait = int(argv[0]), argv[1], 0
        for key, limit in zip(keys, map(int, argv[2:]), strict=True):
            cutoff = self.now - window
            members = self.sets.setdefault(key, {})
            for old in [m for m, at in members.items() if at <= cutoff]:
                del members[old]
            if len(members) >= limit:
                oldest = sorted(members.values())[len(members) - limit]
                wait = max(wait, 1, math.ceil(oldest + window - self.now))
        if wait:
            return wait
        for key in keys:
            self.sets[key][member] = self.now
        return 0


@pytest.fixture
def redis_store(monkeypatch):
    """The Redis path of admission, on a store that emulates its scripts.

    The Lua itself runs against a real Redis in the [redis] cases of any_store
    and of test_parallel_requests_share_one_budget.
    """
    store = _ScriptRedis()
    monkeypatch.setattr(admission, "_backend", lambda: store)
    return store


@pytest.mark.parametrize(("proxies", "key_count"), [("", 1), (PROXIES, 2)])
def test_redis_path_releases_the_keys_it_reserved(
    settings, redis_store, proxies, key_count
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = proxies
    peer = UNLISTED_PROXY if not proxies else ADDRESS
    assert _middleware(200)(_post(peer=peer)).status_code == 200
    reserve, release = redis_store.calls
    assert reserve[:2] == (admission._RESERVE, key_count)
    assert release == (admission._RELEASE, key_count, reserve[2])
    assert all(not members for members in redis_store.sets.values())


def test_redis_path_applies_the_peer_and_pair_budgets(redis_store):
    failed = _middleware(400)
    assert failed(_post(email="one@example.test")).status_code == 400
    assert failed(_post(email="one@example.test")).status_code == 400
    assert failed(_post(email="one@example.test")).status_code == 429
    assert failed(_post(email="two@example.test")).status_code == 400
    assert failed(_post(email="three@example.test")).status_code == 429
    assert failed(_post("/accounts/signup/")).status_code == 400
    assert failed(_post(peer="203.0.113.41")).status_code == 400
    redis_store.now += 3600
    assert failed(_post(email="three@example.test")).status_code == 400


def test_redis_path_without_listed_proxies_keeps_only_the_pair_budget(
    settings, redis_store
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    failed = _middleware(400)
    for n in range(10):
        assert (
            failed(
                _post(email=f"user{n}@example.test", peer=UNLISTED_PROXY)
            ).status_code
            == 400
        )
    assert (
        failed(_post(email="user0@example.test", peer=UNLISTED_PROXY)).status_code
        == 400
    )
    assert (
        failed(_post(email="user0@example.test", peer=UNLISTED_PROXY)).status_code
        == 429
    )
    assert {numkeys for _, numkeys, _ in redis_store.calls} == {1}


@pytest.fixture(params=["local", "script", "redis"])
def any_store(request, settings, monkeypatch):
    """Admission on the local store, on the emulated scripts, and on a Redis
    running the scripts themselves (as in
    test_parallel_requests_share_one_budget[redis])."""
    if request.param == "script":
        store = _ScriptRedis()
        monkeypatch.setattr(admission, "_backend", lambda: store)
    elif request.param == "redis":
        _use_test_redis(settings)
    return request.param


@pytest.mark.parametrize(
    ("spent", "shared", "separate"),
    [
        (
            "/accounts/password-reset-initiate/",
            [],
            ["/accounts/token/", "/accounts/token/refresh/", "/accounts/signup/"],
        ),
        (
            "/accounts/token/refresh/",
            ["/accounts/token/", "/accounts/login/"],
            ["/accounts/password-reset-initiate/", "/accounts/signup/", SIGNIN_UNLOCK],
        ),
        (
            SIGNIN_UNLOCK,
            [],
            ["/accounts/token/", "/accounts/password-reset-initiate/"],
        ),
        (
            "/accounts/signup/",
            ["/accounts/aws-marketplace/signup/", "/accounts/gcp-marketplace/signup/"],
            ["/accounts/token/", "/accounts/aws-marketplace/verify-token/"],
        ),
        (
            "/accounts/aws-marketplace/verify-token/",
            ["/accounts/gcp-marketplace/verify-token/"],
            ["/accounts/token/", "/accounts/password-reset-initiate/"],
        ),
    ],
    ids=["reset", "refresh", "signin-unlock", "signup", "marketplace-verify"],
)
def test_each_route_group_spends_its_own_peer_budget(
    any_store, settings, spent, shared, separate
):
    settings.AUTH_SECURITY_PAIR_LIMIT = 10
    failed = _middleware(400)
    for _ in range(3):
        assert failed(_post(spent)).status_code == 400
    for path in [spent, *shared]:
        assert failed(_post(path)).status_code == 429
    for path in separate:
        assert failed(_post(path)).status_code == 400


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/accounts/token/", 200),
        ("/accounts/token/refresh/", 200),
        (SIGNIN_UNLOCK, 200),
        ("/accounts/aws-marketplace/verify-token/", 302),
        ("/accounts/gcp-marketplace/verify-token/", 302),
    ],
)
def test_successes_give_back_their_peer_and_pair_slots(
    any_store, settings, path, status
):
    settings.AUTH_SECURITY_IP_LIMIT = 1
    settings.AUTH_SECURITY_PAIR_LIMIT = 1
    succeeding = _middleware(status)
    for _ in range(3):
        assert succeeding(_post(path)).status_code == status


def test_a_cleared_sign_in_pair_frees_only_that_peer_and_email(any_store, settings):
    """The key clear_signin_pair builds is the one admit reserved, on every
    store; the peer budget and the other peer's pair keep their counts."""
    settings.AUTH_SECURITY_PAIR_LIMIT = 1
    other = "203.0.113.41"
    failed = _middleware(400)
    for peer in (ADDRESS, other):
        assert failed(_post(peer=peer)).status_code == 400
        assert failed(_post(peer=peer)).status_code == 429
    # Normalized as admit normalizes the email it reads.
    admission.clear_signin_pair(" Example@Example.test ", ADDRESS)
    assert failed(_post(peer=other)).status_code == 429
    assert failed(_post(peer=ADDRESS)).status_code == 400
    # The peer budget (three) still counts the reservation from before.
    assert failed(_post(email="two@example.test")).status_code == 400
    assert failed(_post(email="three@example.test")).status_code == 429


def test_a_redeemed_unlock_lets_its_peer_reach_sign_in_again(any_store):
    """The redeeming peer's own refused sign-ins no longer hold it back; the
    pair of every other peer keeps its count."""
    owner = SimpleNamespace(pk=uuid4(), email="example@example.test")
    other = "203.0.113.41"
    failed = _middleware(400)
    for peer in (ADDRESS, other):
        for expected in (400, 400, 429):
            assert failed(_post(peer=peer)).status_code == expected

    token = issue_signin_unlock_token(owner)
    redeemed, _ = consume_signin_unlock_token(
        token, client_ip=ADDRESS, keep_account_block=True
    )

    assert redeemed is True
    assert failed(_post(peer=ADDRESS)).status_code == 400
    assert failed(_post(peer=other)).status_code == 429


def test_sign_in_unlock_pairs_are_keyed_on_the_link_token(redis_store, settings):
    settings.AUTH_SECURITY_PAIR_LIMIT = 1
    failed = _middleware(400)

    def redeem(token):
        return failed(
            RequestFactory().post(
                SIGNIN_UNLOCK,
                data={"token": token},
                content_type="application/json",
                REMOTE_ADDR=ADDRESS,
            )
        )

    assert redeem("synthetic-unlock-one").status_code == 400
    assert redeem("synthetic-unlock-one").status_code == 429
    assert redeem("synthetic-unlock-two").status_code == 400
    reserved = " ".join(key for _, _, keys in redis_store.calls for key in keys)
    assert "synthetic-unlock" not in reserved


@pytest.mark.parametrize(
    "path", ["/accounts/signup/", "/accounts/password-reset-initiate/"]
)
def test_sign_up_and_reset_successes_stay_counted(any_store, settings, path):
    settings.AUTH_SECURITY_IP_LIMIT = 1
    succeeding = _middleware(200)
    assert succeeding(_post(path, email="one@example.test")).status_code == 200
    assert succeeding(_post(path, email="two@example.test")).status_code == 429


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("/accounts/aws-marketplace/verify-token/", "x-amzn-marketplace-token"),
        ("/accounts/gcp-marketplace/verify-token/", "x-gcp-marketplace-token"),
    ],
)
def test_marketplace_verify_pairs_are_keyed_on_the_token(
    redis_store, settings, path, field
):
    settings.AUTH_SECURITY_PAIR_LIMIT = 1
    failed = _middleware(400)
    one, two = "synthetic-marketplace-one", "synthetic-marketplace-two"
    assert failed(_form(path, f"{field}={one}")).status_code == 400
    assert failed(_form(path, f"{field}={one}")).status_code == 429
    # The first value counts, as the views read it.
    assert failed(_form(path, f"{field}={one}&{field}={two}")).status_code == 429
    assert failed(_form(path, f"{field}={two}")).status_code == 400
    reserved = " ".join(key for _, _, keys in redis_store.calls for key in keys)
    assert "synthetic-marketplace" not in reserved


@pytest.mark.parametrize("path", ["/accounts/token/", "/accounts/token/refresh/"])
def test_failed_release_keeps_the_issued_response(path, redis_store):
    redis_store.release_error = RedisConnectionError("store unavailable")
    with capture_logs() as logs:
        response = _middleware(200)(_post(path))
    assert response.status_code == 200
    failed = [e for e in logs if e["event"] == "auth_admission_release_failed"]
    assert [e["error_type"] for e in failed] == ["ConnectionError"]
    assert ADDRESS not in str(logs)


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
