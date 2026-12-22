from contextvars import copy_context
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import structlog
from django.http import HttpResponse
from redis.exceptions import ConnectionError as RedisConnectionError
from structlog.contextvars import merge_contextvars
from structlog.testing import capture_logs

from accounts import authentication
from accounts.models import User
from accounts.services import auth_security_rate
from tfc.logging.config import get_logging_config, get_processors
from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.logging.processors import (
    AUTH_FLOW_LOGGERS,
    REQUEST_IDENTITY_KEYS,
    scrub_auth_flow_request_identity,
)
from tfc.middleware.auth_monitoring import AuthMonitoringMiddleware
from tfc.telemetry.middleware import OTelContextMiddleware


@pytest.mark.unit
@pytest.mark.parametrize(
    "status_code,route", [(401, "accounts/<str:code>/"), (403, None)]
)
def test_auth_failure_log_omits_request_identifiers(rf, settings, status_code, route):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ["198.51.100.0/24"]
    address = "192.0.2.17"
    username = "synthetic-user@example.test"
    code = "synthetic-private-segment"
    request = rf.get(f"/accounts/{code}/", REMOTE_ADDR=address)
    request.user = User(email=username)
    request.user.username = username
    if route is not None:
        request.resolver_match = SimpleNamespace(route=route)

    middleware = OTelContextMiddleware(
        CallbackRequestMiddleware(
            AuthMonitoringMiddleware(lambda _: HttpResponse(status=status_code))
        )
    )
    with capture_logs(processors=[merge_contextvars]) as logs:
        response = copy_context().run(middleware, request)

    assert response.status_code == status_code
    (record,) = [entry for entry in logs if entry["event"] == "auth_failure"]
    assert record["http_method"] == "GET"
    assert record["log_level"] == "warning"
    assert record["status_code"] == status_code
    assert record["route"] == route
    for value in (code, address, username):
        assert value not in str(record)


@pytest.mark.unit
def test_request_identity_scrub_is_scoped_to_auth_flow_loggers():
    identity = {key: f"synthetic-{key}" for key in REQUEST_IDENTITY_KEYS}
    kept = {"request_id": "r-1", "http_method": "POST", "user_id": "u-1"}
    for name in sorted(AUTH_FLOW_LOGGERS):
        scrubbed = scrub_auth_flow_request_identity(
            None, "info", {"event": "e", "logger": name, **identity, **kept}
        )
        assert scrubbed == {"event": "e", "logger": name, **kept}
        by_logger = scrub_auth_flow_request_identity(
            SimpleNamespace(name=name), "info", {"event": "e", **identity}
        )
        assert by_logger == {"event": "e"}

    other = {"event": "e", "logger": "accounts.views.other", **identity, **kept}
    assert scrub_auth_flow_request_identity(None, "info", dict(other)) == other


@pytest.mark.unit
def test_request_identity_scrub_runs_after_context_merge(tmp_path):
    pre_chain = get_logging_config(str(tmp_path))["formatters"]["structured"][
        "foreign_pre_chain"
    ]
    for chain in (get_processors(), pre_chain):
        scrub = chain.index(scrub_auth_flow_request_identity)
        assert chain.index(structlog.contextvars.merge_contextvars) < scrub
        assert chain.index(structlog.stdlib.add_logger_name) < scrub


# Synthetic request identity, bound the way the request middlewares bind it.
_BOUND_IDENTITY = {
    "client_ip": "192.0.2.41",
    "ip": "192.0.2.42",
    "user_email": "bound-context-person@example.test",
    "http_path": "/accounts/bound-context-path-marker/",
}


@pytest.mark.unit
@pytest.mark.parametrize("fallback", ["not_throttled", "not_refunded"])
def test_rate_limit_cache_warning_omits_request_identity(rf, fallback):
    """The auth rate limiter's cache-outage warnings run inside sign-up and
    password-reset requests: the configured chain drops the bound request
    identity from them, while another logger in the same request keeps it."""
    request = rf.post("/admin/login/")
    middleware = authentication.AuthMonitoringMiddleware(
        lambda _: HttpResponse(status=200)
    )
    if fallback == "not_throttled":
        throttle = {"side_effect": RedisConnectionError("unreachable")}
    else:

        def reserve(req):
            req._sign_in_reservation = ("synthetic-reservation",)
            return None

        throttle = {"side_effect": reserve}
    chain = [p for p in get_processors() if p is not structlog.stdlib.filter_by_level]

    def run():
        structlog.contextvars.bind_contextvars(**_BOUND_IDENTITY)
        response = middleware(request)
        structlog.get_logger("tfc.tests.request_identity_control").info("control")
        return response

    with (
        patch.object(authentication, "is_oss", return_value=False),
        patch.object(authentication, "admission_route", return_value=None),
        patch.object(
            authentication.AuthMonitoringMiddleware, "_refuse_throttled", **throttle
        ),
        patch.object(
            authentication.AuthMonitoringMiddleware,
            "_sign_in_failed",
            return_value=False,
        ),
        patch.object(
            authentication.AuthMonitoringMiddleware,
            "_refund",
            side_effect=RedisConnectionError("unreachable"),
        ),
        capture_logs(processors=chain) as logs,
    ):
        response = copy_context().run(run)

    assert response.status_code == 200
    (record,) = [e for e in logs if e["event"] == "auth_rate_limit_cache_unavailable"]
    assert record["logger"] == "accounts.auth_rate_limit"
    assert record["fallback"] == fallback
    for key in REQUEST_IDENTITY_KEYS:
        assert key not in record
    for value in _BOUND_IDENTITY.values():
        assert value not in str(record)
    # Positive control: the context was bound and the scrub is scoped. The
    # chain drops personal fields (user_email, client_ip, ip) from every
    # logger, while non-personal request keys like http_path stay.
    (control,) = [e for e in logs if e["event"] == "control"]
    assert control["http_path"] == _BOUND_IDENTITY["http_path"]
    for key in ("client_ip", "ip"):
        assert key not in control


@pytest.mark.unit
def test_signup_admission_outage_log_omits_request_identity(rf, settings):
    """Sign-up and password-reset POSTs pass admission first. Its outage
    warning drops the bound request identity like the sign-up events do."""
    settings.AUTH_SECURITY_RATE_LIMIT_ENABLED = True
    request = rf.post("/accounts/signup/", data="{}", content_type="application/json")
    chain = [p for p in get_processors() if p is not structlog.stdlib.filter_by_level]

    def run():
        structlog.contextvars.bind_contextvars(**_BOUND_IDENTITY)
        response = auth_security_rate.admit(
            request, "signup", lambda _: HttpResponse(status=200)
        )
        structlog.get_logger("tfc.tests.request_identity_control").info("control")
        return response

    with (
        patch.object(
            auth_security_rate, "_reserve", side_effect=RuntimeError("store down")
        ),
        capture_logs(processors=chain) as logs,
    ):
        response = copy_context().run(run)

    assert response.status_code == 503
    (record,) = [e for e in logs if e["event"] == "auth_admission_unavailable"]
    assert record["logger"] == "accounts.services.auth_security_rate"
    assert record["route"] == "signup"
    assert record["error_type"] == "RuntimeError"
    for key in REQUEST_IDENTITY_KEYS:
        assert key not in record
    for value in _BOUND_IDENTITY.values():
        assert value not in str(record)
    (control,) = [e for e in logs if e["event"] == "control"]
    assert control["http_path"] == _BOUND_IDENTITY["http_path"]
    for key in ("client_ip", "ip"):
        assert key not in control
