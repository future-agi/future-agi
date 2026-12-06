from contextvars import copy_context
from types import SimpleNamespace

import pytest
from django.http import HttpResponse
from structlog.contextvars import merge_contextvars
from structlog.testing import capture_logs

from accounts.models import User
from tfc.logging.middleware import CallbackRequestMiddleware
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
@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_monitoring_events_drop_bound_request_identity(rf, settings, status_code):
    """Through the configured processor chain, with the request identity bound
    as the middlewares bind it, no auth-monitoring record carries it, while a
    logger outside the auth flows still does (the positive control)."""
    from accounts.tests.request_identity import (
        assert_control_keeps_request_identity,
        assert_no_request_identity,
        auth_flow_records,
        bind_request_identity,
        configured_capture,
        log_control_event,
    )

    settings.AUTH_TRUSTED_PROXY_CIDRS = ["198.51.100.0/24"]
    address = "192.0.2.27"
    username = "synthetic-monitored-user@example.test"
    code = "synthetic-monitored-segment"
    request = rf.get(f"/accounts/{code}/", REMOTE_ADDR=address)
    request.user = User(email=username)

    def view(_):
        bind_request_identity()
        log_control_event()
        return HttpResponse(status=status_code)

    middleware = OTelContextMiddleware(
        CallbackRequestMiddleware(AuthMonitoringMiddleware(view))
    )
    with configured_capture() as logs:
        response = copy_context().run(middleware, request)

    assert response.status_code == status_code
    records = auth_flow_records(logs)
    (record,) = [entry for entry in records if entry["event"] == "auth_failure"]
    assert record["logger"] == "tfc.middleware.auth_monitoring"
    assert record["status_code"] == status_code
    assert_no_request_identity(records, code, address, username)
    assert_control_keeps_request_identity(logs)


@pytest.mark.unit
def test_request_identity_scrub_is_scoped_to_the_auth_flow_loggers():
    from tfc.logging.processors import (
        AUTH_FLOW_LOGGERS,
        REQUEST_IDENTITY_KEYS,
        scrub_auth_flow_request_identity,
    )

    identity = {key: f"synthetic-{key}" for key in REQUEST_IDENTITY_KEYS}
    kept = {"request_id": "r-1", "http_method": "POST", "user_id": "u-1"}
    for name in sorted(AUTH_FLOW_LOGGERS):
        scrubbed = scrub_auth_flow_request_identity(
            None, "info", {"event": "e", "logger": name, **identity, **kept}
        )
        assert scrubbed == {"event": "e", "logger": name, **kept}
        # Before add_logger_name has run, the bound logger's own name is used.
        by_logger = scrub_auth_flow_request_identity(
            SimpleNamespace(name=name), "info", {"event": "e", **identity}
        )
        assert by_logger == {"event": "e"}

    other = {"event": "e", "logger": "accounts.views.other", **identity, **kept}
    assert scrub_auth_flow_request_identity(None, "info", dict(other)) == other


@pytest.mark.unit
def test_request_identity_scrub_runs_after_the_context_merge(tmp_path):
    """Both configured chains merge the request context and name the logger
    before the scrub runs; otherwise it would see neither."""
    import structlog

    from tfc.logging.config import get_logging_config, get_processors
    from tfc.logging.processors import scrub_auth_flow_request_identity

    pre_chain = get_logging_config(str(tmp_path))["formatters"]["structured"][
        "foreign_pre_chain"
    ]
    for chain in (get_processors(), pre_chain):
        scrub = chain.index(scrub_auth_flow_request_identity)
        assert chain.index(structlog.contextvars.merge_contextvars) < scrub
        assert chain.index(structlog.stdlib.add_logger_name) < scrub
