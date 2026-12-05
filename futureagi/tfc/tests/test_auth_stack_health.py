"""GET /health/auth/: an uptime check for sign-in and sign-up.

It goes through the deployed middleware and the default authentication
classes with no credentials, probes the cache, the database and token
encryption with fixed values, and answers 200 with a fixed marker, or 503
when one of them is down. It never calls reCAPTCHA, never reads a user and
never writes to the database.
"""

import socket
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError
from django.test import override_settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE

URL = "/health/auth/"
OK_BODY = {"status": True, "result": "auth-stack-ok"}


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
    assert response.status_code == 503
    body = response.json()
    assert body["status"] is False
    assert body["result"] == "auth-stack-unavailable"


@pytest.mark.django_db
def test_auth_health_returns_marker_without_credentials(anon_client):
    response = anon_client.get(URL)

    assert response.status_code == 200
    assert response.json() == OK_BODY


@pytest.mark.django_db
def test_auth_health_returns_marker_through_deployed_middleware(
    anon_client, deployed_middleware
):
    response = anon_client.get(URL)

    assert response.status_code == 200
    assert response.json() == OK_BODY


@pytest.mark.django_db
def test_auth_health_answers_head(anon_client):
    response = anon_client.head(URL)

    assert response.status_code == 200


@pytest.mark.django_db
def test_auth_health_runs_one_query_and_reads_no_user(
    anon_client, django_assert_num_queries
):
    """The only query is the database probe: no user lookup, no write."""
    with django_assert_num_queries(1) as captured:
        response = anon_client.get(URL)

    assert response.status_code == 200
    sql = [query["sql"] for query in captured.captured_queries]
    assert sql == ["SELECT 1"]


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
    ):
        response = anon_client.get(URL)

    assert response.status_code == 200
    signup_recaptcha.assert_not_called()
    login_recaptcha.assert_not_called()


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
