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
