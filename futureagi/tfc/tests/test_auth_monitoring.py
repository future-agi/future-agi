from contextvars import copy_context
from types import SimpleNamespace

import pytest
import structlog
from django.http import HttpResponse
from structlog.contextvars import merge_contextvars
from structlog.testing import capture_logs

from accounts.models import User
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
