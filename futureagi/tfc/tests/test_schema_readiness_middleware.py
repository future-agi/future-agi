import json
import logging
from unittest.mock import Mock, patch

import pytest
from django.db import OperationalError, connection
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings

from tfc.middleware.schema_readiness import SchemaReadinessMiddleware
from tfc.schema_readiness import SchemaReadinessChecker, SchemaState
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE
from tfc.settings.settings import STARTUP_SCHEMA_GUARD_ENABLED

CHECK = "tfc.middleware.schema_readiness.schema_readiness.check"
GUARD = "tfc.middleware.schema_readiness.SchemaReadinessMiddleware"
NO_GATEWAY_KEY = "tfc.middleware.schema_readiness._app_has_no_gateway_key"


@pytest.fixture
def deployed_client():
    with override_settings(
        MIDDLEWARE=DEPLOYED_MIDDLEWARE,
        STARTUP_SCHEMA_GUARD_ENABLED=True,
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=["https://app.example.com"],
    ):
        yield Client()


def test_guard_is_installed_before_session_auth_and_other_db_middleware():
    assert GUARD in DEPLOYED_MIDDLEWARE
    position = DEPLOYED_MIDDLEWARE.index(GUARD)
    assert DEPLOYED_MIDDLEWARE[:position] == [
        "django.middleware.security.SecurityMiddleware",
        "whitenoise.middleware.WhiteNoiseMiddleware",
        # Outside CORS so it can drop credentials from untrusted preflights. It
        # reads the database only after a view answered 2xx, never before the
        # guard has let the request through.
        "accounts.middleware.refresh_cookie.RefreshTokenCookieMiddleware",
        "corsheaders.middleware.CorsMiddleware",
        "tfc.middleware.cors_origin.OriginCheckMiddleware",
    ]
    for middleware in (
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "accounts.authentication.AuthMonitoringMiddleware",
    ):
        assert position < DEPLOYED_MIDDLEWARE.index(middleware)


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/agentcc/org-configs/bulk/"),
        ("get", "/agentcc/api-keys/bulk/"),
        ("get", "/api/setup-checks/"),
        ("post", "/accounts/signup/"),
        ("post", "/accounts/token/"),
    ],
)
def test_pending_returns_retryable_envelope_before_session_or_auth(
    deployed_client, method, path
):
    with (
        patch(CHECK, return_value=SchemaState.PENDING),
        # A pending schema that holds a gateway key (see below for one that
        # does not).
        patch(NO_GATEWAY_KEY, return_value=False),
        patch(
            "django.contrib.sessions.middleware.SessionMiddleware.process_request",
            side_effect=AssertionError(
                "Session middleware reached before schema readiness"
            ),
        ) as session,
        patch(
            "django.contrib.auth.middleware.AuthenticationMiddleware.process_request",
            side_effect=AssertionError(
                "Authentication reached before schema readiness"
            ),
        ) as auth,
    ):
        response = getattr(deployed_client, method)(
            path, HTTP_ORIGIN="https://app.example.com"
        )

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    assert response["Access-Control-Allow-Origin"] == "https://app.example.com"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response.json() == {
        "status": False,
        "type": "service_unavailable",
        "code": "initializing",
        "detail": "The platform is still initializing; retry shortly.",
        "message": "The platform is still initializing; retry shortly.",
        "error": "The platform is still initializing; retry shortly.",
        "result": "The platform is still initializing; retry shortly.",
    }
    session.assert_not_called()
    auth.assert_not_called()


@pytest.mark.django_db
def test_health_still_answers_without_checking_schema(deployed_client):
    with patch(CHECK, return_value=SchemaState.PENDING) as check:
        response = deployed_client.get("/health/")

    assert response.status_code == 200
    assert response.json()["status"] is True
    assert "Retry-After" not in response
    check.assert_not_called()


def test_cors_preflight_still_answers_without_checking_schema(deployed_client):
    with patch(CHECK, return_value=SchemaState.PENDING) as check:
        response = deployed_client.options(
            "/agentcc/api-keys/bulk/",
            HTTP_ORIGIN="https://app.example.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )

    assert response.status_code == 200
    assert response["Access-Control-Allow-Origin"] == "https://app.example.com"
    assert "GET" in response["Access-Control-Allow-Methods"]
    check.assert_not_called()


@override_settings(STARTUP_SCHEMA_GUARD_ENABLED=True)
def test_options_that_is_not_a_preflight_waits_for_the_schema():
    # DRF authenticates OPTIONS too, which reads tables that may not exist yet.
    downstream = Mock(return_value=HttpResponse("options response"))
    request = RequestFactory().options(
        "/agentcc/api-keys/bulk/", HTTP_X_API_KEY="org-api-key"
    )
    with patch(CHECK, return_value=SchemaState.PENDING):
        response = SchemaReadinessMiddleware(downstream)(request)

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    downstream.assert_not_called()


def test_pending_responses_are_not_logged_as_errors(deployed_client):
    request_logger = logging.getLogger("django.request")
    with (
        patch(CHECK, return_value=SchemaState.PENDING),
        patch(NO_GATEWAY_KEY, return_value=False),
        patch.object(request_logger, "error") as error,
        patch.object(request_logger, "warning") as warning,
        patch.object(request_logger, "debug") as debug,
    ):
        response = deployed_client.get("/agentcc/api-keys/bulk/")

    assert response.status_code == 503
    error.assert_not_called()
    warning.assert_not_called()
    debug.assert_called_once()


@pytest.mark.django_db
def test_unavailable_preserves_setup_diagnostics(deployed_client):
    from tfc.views.setup_checks import CHECKS

    probes = {check["id"]: True for check in CHECKS}
    probes["database"] = False
    with (
        patch(CHECK, return_value=SchemaState.UNAVAILABLE),
        patch("tfc.views.setup_checks.is_oss", return_value=True),
        patch("tfc.views.setup_checks._run_probes", return_value=probes),
    ):
        response = deployed_client.get("/api/setup-checks/")

    assert response.status_code == 200
    row = next(c for c in response.json()["result"]["checks"] if c["id"] == "database")
    assert row["status"] == "failed"
    assert "Retry-After" not in response


@pytest.mark.django_db
def test_real_missing_recorder_blocks_bulk_then_recovers_in_the_same_process(
    deployed_client,
):
    checker = SchemaReadinessChecker()
    clock = Mock(return_value=0)
    # The rename rolls back with the test transaction, even if an assertion fails.
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE django_migrations RENAME TO guard_saved_migrations")
    with (
        patch("tfc.middleware.schema_readiness.schema_readiness", checker),
        patch("tfc.schema_readiness.monotonic", clock),
    ):
        pending = deployed_client.get("/agentcc/api-keys/bulk/")
        assert pending.status_code == 503
        # The test database holds no gateway key, so the gateway's key sync is
        # told so (test_gateway_key_sync_reads_migrations_pending_while_no_key_exists).
        assert pending.json()["code"] == "migrations_pending"
        assert deployed_client.get("/health/").json()["status"] is True

        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE guard_saved_migrations RENAME TO django_migrations"
            )
        clock.return_value = 5
        recovered = deployed_client.get("/agentcc/api-keys/bulk/")

    assert checker.check() is SchemaState.READY
    assert recovered.status_code == 403
    assert recovered.json()["code"] == "permission_denied"
    assert "Retry-After" not in recovered


MIGRATIONS_PENDING_ENVELOPE = {
    "status": False,
    "type": "service_unavailable",
    "code": "migrations_pending",
    "detail": "The database holds no gateway key yet: its migrations have not finished.",
    "message": "The database holds no gateway key yet: its migrations have not finished.",
    "error": "The database holds no gateway key yet: its migrations have not finished.",
    "result": "The database holds no gateway key yet: its migrations have not finished.",
}


@pytest.mark.django_db
def test_gateway_key_sync_reads_migrations_pending_while_no_key_exists(
    deployed_client, organization, workspace
):
    # A new install with bundled datastores: the Helm chart's post-install
    # bootstrap job runs only once the gateway is ready, and the gateway is
    # ready once its key sync loads a list or is told 503 migrations_pending
    # (agentcc-gateway internal/auth/sync.go): the app has made no key.
    # "initializing" would hold the gateway, and so the install, forever; and
    # once the job has made the key table, it would take the gateway out of
    # service until the job ends, failing a `helm test` run right after it.
    from agentcc.models import AgentccAPIKey

    with (
        patch(CHECK, return_value=SchemaState.PENDING),
        patch(
            "django.contrib.sessions.middleware.SessionMiddleware.process_request",
            side_effect=AssertionError(
                "Session middleware reached before schema readiness"
            ),
        ) as session,
    ):
        with connection.cursor() as cursor:
            # Rolls back with the test transaction, even if an assertion fails.
            cursor.execute("ALTER TABLE agentcc_api_key RENAME TO guard_saved_api_key")
        no_table = deployed_client.get("/agentcc/api-keys/bulk/?limit=500")
        org_configs = deployed_client.get("/agentcc/org-configs/bulk/")
        post = deployed_client.post("/agentcc/api-keys/bulk/")
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE guard_saved_api_key RENAME TO agentcc_api_key")
        empty_table = deployed_client.get("/agentcc/api-keys/bulk/?limit=500")
        AgentccAPIKey.objects.create(
            gateway_key_id="gw-guard",
            name="gw-guard",
            organization=organization,
            workspace=workspace,
            key_hash="c" * 64,
            status=AgentccAPIKey.ACTIVE,
        )
        with_key = deployed_client.get("/agentcc/api-keys/bulk/?limit=500")

    for missing in (no_table, empty_table):
        assert missing.status_code == 503
        assert missing["Retry-After"] == "5"
        # The gateway reads the first 1024 bytes of a failed sync's body.
        assert len(missing.content) <= 1024
        assert json.loads(missing.content[:1024])["code"] == "migrations_pending"
        assert missing.json() == MIGRATIONS_PENDING_ENVELOPE
    # Only the gateway's key list says so; every other request waits as before.
    assert org_configs.status_code == 503
    assert org_configs.json()["code"] == "initializing"
    assert post.status_code == 503
    assert post.json()["code"] == "initializing"
    # A pending schema that holds a key is not "no key".
    assert with_key.status_code == 503
    assert with_key.json()["code"] == "initializing"
    session.assert_not_called()


@override_settings(STARTUP_SCHEMA_GUARD_ENABLED=True)
def test_gateway_key_sync_stays_initializing_when_the_database_cannot_say():
    downstream = Mock(return_value=HttpResponse("normal response"))
    request = RequestFactory().get("/agentcc/api-keys/bulk/")
    with (
        patch(CHECK, return_value=SchemaState.PENDING),
        patch(
            "tfc.middleware.schema_readiness.connections",
            {
                "default": Mock(
                    introspection=Mock(
                        table_names=Mock(side_effect=OperationalError("down"))
                    )
                )
            },
        ),
    ):
        response = SchemaReadinessMiddleware(downstream)(request)

    assert response.status_code == 503
    assert json.loads(response.content)["code"] == "initializing"
    downstream.assert_not_called()


@pytest.mark.parametrize("state", [SchemaState.READY, SchemaState.UNAVAILABLE])
@override_settings(STARTUP_SCHEMA_GUARD_ENABLED=True)
def test_non_pending_passes_the_same_request_and_response_through(state):
    downstream = Mock(return_value=HttpResponse("diagnostic response", status=200))
    request = RequestFactory().get("/api/setup-checks/")
    with patch(CHECK, return_value=state):
        response = SchemaReadinessMiddleware(downstream)(request)

    assert response is downstream.return_value
    downstream.assert_called_once_with(request)


def test_disabled_by_default_does_not_check_or_change_requests():
    assert STARTUP_SCHEMA_GUARD_ENABLED is False
    downstream = Mock(return_value=HttpResponse("normal response"))
    request = RequestFactory().get("/api/setup-checks/")
    with override_settings(STARTUP_SCHEMA_GUARD_ENABLED=False), patch(CHECK) as check:
        response = SchemaReadinessMiddleware(downstream)(request)

    assert response is downstream.return_value
    downstream.assert_called_once_with(request)
    check.assert_not_called()
