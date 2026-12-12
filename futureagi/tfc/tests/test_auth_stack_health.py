"""GET /health/auth/: an uptime check for sign-in and sign-up.

It goes through the deployed middleware and the default authentication
classes with no credentials, probes the cache (a fresh marker written and
read back), the database (answering, not in recovery, not read-only) and token
encryption with a fixed payload, and answers 200 with a fixed marker, or 503
when one of them is down. It never calls reCAPTCHA, never reads a user and
never writes to the database.
"""

import re
import socket
import time
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import OperationalError, connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from redis.exceptions import ResponseError
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.settings import api_settings
from rest_framework.test import APIClient

from accounts.authentication import AuthMonitoringMiddleware
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE
from tfc.views import health as health_view

URL = "/health/auth/"
OK_BODY = {"status": True, "result": "auth-stack-ok"}
UNAVAILABLE_BODY = {
    "status": False,
    "type": "service_unavailable",
    "code": "service_unavailable",
    "detail": "auth-stack-unavailable",
    "message": "auth-stack-unavailable",
    "error": "auth-stack-unavailable",
    "result": "auth-stack-unavailable",
}
PROBE_SQL = "SELECT pg_is_in_recovery(), current_setting('transaction_read_only')"
REFUSED_ADDRESS = "203.0.113.41"
# A proxy range that does not list REFUSED_ADDRESS, so admission keys it on its
# own address and the peer budget applies.
PROXIES = "198.51.100.0/24"


# One comment that ends a statement, such as the trace context that SQL
# commenting adds when instrumentation is on. It cannot span a "*/", so an
# earlier comment and the text after it are kept.
_TRAILING_COMMENT = re.compile(r"\s*/\*(?:(?!\*/).)*\*/\s*$", re.DOTALL)


def _statements(captured):
    """The captured SQL statements, each without a trailing comment."""
    sql = (query["sql"] for query in captured.captured_queries)
    return [_TRAILING_COMMENT.sub("", statement) for statement in sql]


def _closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def anon_client():
    """A plain client: no credentials and no injected workspace."""
    return APIClient()


@pytest.fixture
def deployed_middleware():
    """The middleware a deployment runs (the test settings trim it)."""
    with override_settings(MIDDLEWARE=DEPLOYED_MIDDLEWARE):
        yield


@pytest.fixture(autouse=True)
def probe_every_request():
    """These tests check the probes themselves, so every request probes
    afresh. Sharing a result across requests is tested in
    test_auth_health_probe_reuse.py."""
    health_view._auth_probe_result.clear()
    with patch.object(health_view, "_AUTH_PROBE_RESULT_SECONDS", 0):
        yield
    health_view._auth_probe_result.clear()


@pytest.fixture
def authenticator_spy():
    """A pass-through spy on the project's default authenticator, so a test
    can tell it ran for the request rather than being skipped."""
    authenticator = api_settings.DEFAULT_AUTHENTICATION_CLASSES[0]
    with patch.object(
        authenticator,
        "authenticate",
        autospec=True,
        side_effect=authenticator.authenticate,
    ) as spy:
        yield spy


@pytest.fixture
def refused_address():
    """A hosted deployment whose sign-in admission budget refuses one address.

    The address's sign-in peer budget is one slot, spent by a failed sign-in,
    on a cache of its own.
    """
    with (
        override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": f"auth-health-{uuid4().hex}",
                }
            },
            AUTH_TRUSTED_PROXY_CIDRS=PROXIES,
            AUTH_SECURITY_RATE_LIMIT_ENABLED=True,
            AUTH_SECURITY_IP_LIMIT=1,
        ),
        patch("accounts.authentication.is_oss", return_value=False),
    ):
        failed = AuthMonitoringMiddleware(lambda request: HttpResponse(status=400))
        first = RequestFactory().post(
            "/accounts/token/",
            data={"email": "first@example.test"},
            content_type="application/json",
            REMOTE_ADDR=REFUSED_ADDRESS,
        )
        assert failed(first).status_code == 400
        yield REFUSED_ADDRESS


@pytest.fixture
def cache_down_port():
    """The default cache on a Redis nothing listens on, behind the deployed
    middleware, as in test_cache_outage."""
    port = _closed_port()
    with override_settings(
        MIDDLEWARE=DEPLOYED_MIDDLEWARE,
        CACHES={
            "default": {
                "BACKEND": "django_redis.cache.RedisCache",
                "LOCATION": f"redis://127.0.0.1:{port}/0",
                "OPTIONS": {
                    "CLIENT_CLASS": "django_redis.client.DefaultClient",
                    "SOCKET_CONNECT_TIMEOUT": 1,
                    "SOCKET_TIMEOUT": 1,
                },
            }
        },
    ):
        yield port


def _assert_unavailable(response):
    """The fixed 503 body, key for key: nothing about the failed probe."""
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE_BODY


def _assert_authenticator_ran(spy):
    spy.assert_called_once()
    assert spy.call_args.args[1].path == URL


@pytest.mark.django_db
def test_auth_health_returns_marker_without_credentials(anon_client, authenticator_spy):
    response = anon_client.get(URL)

    assert response.status_code == 200
    assert response.json() == OK_BODY
    _assert_authenticator_ran(authenticator_spy)


@pytest.mark.django_db
def test_auth_health_returns_marker_through_deployed_middleware(
    anon_client, deployed_middleware, authenticator_spy
):
    response = anon_client.get(URL)

    assert response.status_code == 200
    assert response.json() == OK_BODY
    _assert_authenticator_ran(authenticator_spy)


@pytest.mark.django_db
def test_auth_health_answers_an_address_the_sign_in_limit_refuses(
    anon_client, deployed_middleware, refused_address
):
    """Admission refuses the address (a sign-in from it, for any email, answers
    429), and this endpoint still answers it: admission never counts it."""
    refused = anon_client.post(
        "/accounts/token/",
        {"email": "second@example.test"},
        format="json",
        REMOTE_ADDR=refused_address,
    )
    assert refused.status_code == 429
    assert refused.json()["result"]["error_code"] == "AUTH_RATE_LIMITED"

    response = anon_client.get(URL, REMOTE_ADDR=refused_address)

    assert response.status_code == 200
    assert response.json() == OK_BODY


@pytest.mark.django_db
def test_auth_health_preserves_ip_attempt_counters(anon_client, deployed_middleware):
    address = "203.0.113.142"
    counters = {
        f"sign_in_failures_{address}": 1,
        f"signup_requests_{address}": [time.time()],
    }
    assert not cache.get(f"blocked_ip_{address}")
    cache.set_many(counters, timeout=60)
    try:
        with patch("accounts.authentication.is_oss", return_value=False):
            response = anon_client.get(URL, REMOTE_ADDR=address)

        assert response.status_code == 200
        assert cache.get_many(counters) == counters
    finally:
        cache.delete_many(counters)


@pytest.mark.django_db
def test_auth_health_answers_head(anon_client):
    response = anon_client.head(URL)

    assert response.status_code == 200


@pytest.mark.django_db
def test_auth_health_runs_one_query_and_reads_no_user(anon_client):
    """The only query is the database probe: no user lookup, no write."""
    # The first request in a process can also run one-time setup that queries
    # the database. It is made first, so only this request's own queries are
    # measured; every request probes afresh here.
    assert anon_client.get(URL).status_code == 200
    with CaptureQueriesContext(connection) as captured:
        response = anon_client.get(URL)

    assert response.status_code == 200
    sql = _statements(captured)
    assert sql == [PROBE_SQL], sql


@pytest.mark.django_db
def test_auth_health_reads_no_user_and_writes_nothing_through_deployed_middleware(
    anon_client, deployed_middleware
):
    """With the deployed middleware too, every query is a read, the database
    probe among them, and none touches a user table."""
    with CaptureQueriesContext(connection) as captured:
        response = anon_client.get(URL)

    assert response.status_code == 200
    sql = _statements(captured)
    assert PROBE_SQL in sql, sql
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in sql)
    assert not any("user" in statement.lower() for statement in sql)


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_auth_health_refuses_other_methods(anon_client, method):
    response = getattr(anon_client, method)(URL, {}, format="json")

    assert response.status_code == 405


@pytest.mark.django_db
def test_auth_health_never_calls_recaptcha(anon_client, deployed_middleware):
    with (
        patch("accounts.views.signup.verify_recaptcha") as signup_recaptcha,
        patch("accounts.views.user.verify_recaptcha") as login_recaptcha,
        patch("tfc.views.health.verify_recaptcha", create=True) as health_recaptcha,
    ):
        response = anon_client.get(URL)

    assert response.status_code == 200
    signup_recaptcha.assert_not_called()
    login_recaptcha.assert_not_called()
    health_recaptcha.assert_not_called()


@pytest.mark.django_db
def test_auth_health_is_unavailable_when_the_cache_is_down(
    anon_client, cache_down_port
):
    response = anon_client.get(URL)

    _assert_unavailable(response)
    content = response.content.decode()
    assert "127.0.0.1" not in content
    assert str(cache_down_port) not in content


@pytest.mark.django_db
def test_auth_health_is_unavailable_when_the_cache_refuses_writes(anon_client):
    """A full Redis or a read-only replica still answers reads but refuses
    the writes every sign-in makes."""
    read_only_cache = MagicMock()
    read_only_cache.get.return_value = None
    read_only_cache.set.side_effect = ResponseError(
        "OOM command not allowed when used memory > 'maxmemory'."
    )
    with patch("tfc.views.health.cache", read_only_cache):
        response = anon_client.get(URL)

    _assert_unavailable(response)
    assert "maxmemory" not in response.content.decode()


@pytest.mark.django_db
def test_auth_health_is_unavailable_when_a_cache_write_is_not_read_back(anon_client):
    dropping_cache = MagicMock()
    dropping_cache.get.return_value = None
    with patch("tfc.views.health.cache", dropping_cache):
        response = anon_client.get(URL)

    _assert_unavailable(response)


@pytest.mark.django_db
def test_auth_health_rejects_a_previous_probes_cached_marker(anon_client):
    with patch("tfc.views.health.cache", wraps=cache) as probe_cache:
        assert anon_client.get(URL).status_code == 200
        # The first probe deletes its key, so take its marker from the write.
        stale_marker = probe_cache.set.call_args.args[1]
        assert stale_marker

        # Drop the next write and serve the last successful probe's value.
        probe_cache.set.return_value = None
        probe_cache.get.return_value = stale_marker
        response = anon_client.get(URL)

    _assert_unavailable(response)


@pytest.mark.django_db
def test_auth_health_is_unavailable_when_the_database_is_down(anon_client):
    connections = MagicMock()
    connections.__getitem__.return_value.cursor.side_effect = OperationalError(
        "could not connect to server at db.internal:5432"
    )
    with patch("tfc.views.health.connections", connections):
        response = anon_client.get(URL)

    _assert_unavailable(response)
    assert "db.internal" not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(("in_recovery", "read_only"), [(True, "off"), (False, "on")])
def test_auth_health_is_unavailable_when_the_database_refuses_writes(
    anon_client, in_recovery, read_only
):
    """A standby in recovery or a read-only database answers the query but
    refuses the token rows sign-in writes."""
    connections = MagicMock()
    opened = connections.__getitem__.return_value.cursor.return_value
    opened.__enter__.return_value.fetchone.return_value = (in_recovery, read_only)
    with patch("tfc.views.health.connections", connections):
        response = anon_client.get(URL)

    _assert_unavailable(response)


@pytest.mark.django_db
def test_auth_health_is_unavailable_when_token_encryption_fails(anon_client):
    with patch(
        "tfc.views.health.generate_encrypted_message",
        side_effect=ValueError("bad key"),
    ):
        response = anon_client.get(URL)

    _assert_unavailable(response)


@pytest.mark.django_db
def test_auth_health_turns_a_token_decode_failure_into_503_not_401(anon_client):
    with patch(
        "tfc.views.health.decrypt_message",
        side_effect=AuthenticationFailed("Invalid token encryption"),
    ):
        response = anon_client.get(URL)

    _assert_unavailable(response)


@pytest.mark.django_db
def test_auth_health_is_unavailable_when_a_token_does_not_round_trip(anon_client):
    with patch("tfc.views.health.decrypt_message", return_value={"probe": "other"}):
        response = anon_client.get(URL)

    _assert_unavailable(response)
