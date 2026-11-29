"""Diagnostic properties on the ``api_request`` event and request-id agreement."""

import uuid
from types import SimpleNamespace

import pytest
import structlog
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from rest_framework.response import Response

from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.middleware.posthog_diagnostics import diagnostic_properties
from tfc.middleware.posthog_middleware import PostHogMiddleware
from tfc.telemetry.middleware import OTelContextMiddleware


class _Tracker:
    is_enabled = True

    def __init__(self):
        self.events = []

    def capture(self, **kwargs):
        self.events.append(kwargs)


def _user():
    return SimpleNamespace(
        is_authenticated=True,
        id=uuid.uuid4(),
        email="person@example.com",
        organization=None,
        organization_id=None,
        default_workspace_id=None,
    )


def _capture(response, *, request=None, request_id=None, before=None):
    request = request or RequestFactory().get("/model-hub/things/")
    request.user = _user()
    tracker = _Tracker()
    middleware = PostHogMiddleware(lambda _request: response)
    middleware._tracker = tracker
    structlog.contextvars.clear_contextvars()
    if request_id is not None:
        structlog.contextvars.bind_contextvars(request_id=request_id)
    try:
        if before:
            before(middleware, request)
        middleware(request)
    finally:
        structlog.contextvars.clear_contextvars()
    assert len(tracker.events) == 1
    return tracker.events[0]["properties"]


@pytest.fixture(autouse=True)
def _clean_contextvars():
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


@pytest.fixture(autouse=True)
def _no_deployment_telemetry(monkeypatch):
    # The self-hosted request stream is separate from the analytics event and
    # would otherwise reach for the database on self-hosted test settings.
    from tfc.deployment_telemetry import events

    monkeypatch.setattr(events, "record_request_event", lambda *args: False)


@override_settings(CLOUD_DEPLOYMENT="EU")
def test_event_carries_region_and_request_id():
    properties = _capture(HttpResponse(status=200), request_id="req-123")

    assert properties["region"] == "eu"
    assert properties["request_id"] == "req-123"
    assert "error_code" not in properties
    assert "exception_class" not in properties


@override_settings(CLOUD_DEPLOYMENT="")
def test_self_hosted_event_has_no_region():
    properties = _capture(HttpResponse(status=200), request_id="req-123")

    assert "region" not in properties


@override_settings(CLOUD_DEPLOYMENT="US")
def test_error_envelope_code_is_sent_but_not_its_message():
    response = Response(
        {
            "status": False,
            "code": "rate_limited",
            "message": "person@example.com private detail",
            "detail": "person@example.com private detail",
        },
        status=429,
    )

    properties = _capture(response, request_id="req-1")

    assert properties["error_code"] == "rate_limited"
    assert properties["status_code"] == 429
    assert "private detail" not in repr(properties)


def test_error_code_is_ignored_on_success_and_when_malformed():
    ok = Response({"code": "fine"}, status=200)
    assert "error_code" not in _capture(ok)

    malformed = Response({"code": "not a code: person@example.com"}, status=400)
    assert "error_code" not in _capture(malformed)

    nested = Response({"code": {"value": "x"}}, status=400)
    assert "error_code" not in _capture(nested)


@pytest.mark.parametrize(
    "build, expected",
    [
        (lambda gm: gm.bad_request("person@example.com is not valid"), "invalid"),
        (lambda gm: gm.too_many_requests("person@example.com"), "rate_limited"),
        (lambda gm: gm.internal_server_error_response("boom"), "server_error"),
        (lambda gm: gm.not_found("person@example.com"), "not_found"),
    ],
)
def test_shared_error_helpers_carry_a_code(build, expected):
    from tfc.utils.general_methods import GeneralMethods

    response = build(GeneralMethods())

    properties = _capture(response, request_id="req-2")

    assert properties["error_code"] == expected
    assert "person@example.com" not in repr(
        {k: v for k, v in properties.items() if k != "path"}
    )


def test_unhandled_exception_records_only_the_class_name():
    def raise_first(middleware, request):
        middleware.process_exception(request, KeyError("person@example.com"))

    properties = _capture(HttpResponse(status=500), before=raise_first)

    assert properties["exception_class"] == "KeyError"
    assert "person@example.com" not in repr(
        {k: v for k, v in properties.items() if k != "path"}
    )


def test_process_exception_leaves_django_handling_unchanged():
    middleware = PostHogMiddleware(lambda _request: HttpResponse())
    request = RequestFactory().get("/x/")

    assert middleware.process_exception(request, ValueError("boom")) is None


@pytest.mark.parametrize(
    "value",
    ["", "has space", "x" * 129, "id\nwith-newline", "<script>"],
)
def test_malformed_request_ids_are_dropped(value):
    request = RequestFactory().get("/x/")
    structlog.contextvars.bind_contextvars(request_id=value)

    properties = diagnostic_properties(request, HttpResponse(status=200))

    assert "request_id" not in properties


def _logged_request_id_and_header(**headers):
    seen = {}

    def view(_request):
        seen["request_id"] = structlog.contextvars.get_contextvars().get(
            "request_id"
        )
        return HttpResponse()

    chain = OTelContextMiddleware(CallbackRequestMiddleware(view))
    request = RequestFactory().get("/model-hub/things/", **headers)
    response = chain(request)
    return seen["request_id"], response["X-Request-ID"]


def test_generated_request_id_matches_logs_and_response_header():
    logged, header = _logged_request_id_and_header()

    assert logged
    assert logged == header


def test_client_request_id_is_kept_in_logs_and_response_header():
    logged, header = _logged_request_id_and_header(HTTP_X_REQUEST_ID="client-abc")

    assert logged == header == "client-abc"


def test_correlation_id_only_request_uses_one_id_everywhere():
    logged, header = _logged_request_id_and_header(HTTP_X_CORRELATION_ID="corr-1")

    assert logged == header == "corr-1"
