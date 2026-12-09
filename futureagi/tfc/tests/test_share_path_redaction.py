"""A trace share bearer in a request path never reaches a request-path sink.

The public resolver's bearer is a path segment (tracer/urls.py:
shared/<token>/, shared/<token>/sidebar/, shared/<token>/traces/<trace_id>/)
and the SPA viewer page is /shared/<token>, which reaches the backend in the
Referer of its API calls. Every active sink that names the request path or
URL is redacted by route shape (not resolution: request_started and the
access logs run before or outside it):
- django_structlog request_started / request_finished / request_failed;
- the AuthMonitoringMiddleware "Auth failure" warning and django.request;
- OTelContextMiddleware: the http_path contextvar, the span URL attributes,
  the captured referer/origin headers and the span name hook;
- the Granian and runserver access logs;
- PostHog's api_request path and Sentry's request URL and headers.
Other routes are unchanged and the checkout session redaction still applies.
"""

import logging
import time
from types import SimpleNamespace
from unittest import mock

import pytest
import structlog
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import include, path, resolve

from tfc.settings.settings import MIDDLEWARE as DEPLOYED

pytestmark = pytest.mark.integration
BEARER = "synthetic-share-bearer-Q7xYz0428abc"
TRACE_ID = "0f3c2b1a-0000-4000-8000-000000000428"
SESSION = "synthetic-share-test-session-0428"
SHARE = "/tracer/shared/" + BEARER + "/"
REDACTED = "/tracer/shared/[redacted]/"
SPA_REFERER = "https://app.example.test/shared/" + BEARER + "?tab=spans"
REQUEST_EVENTS = ("request_started", "request_finished", "request_failed")

seen_contextvars = []


def share_view(request, token, trace_id=None):
    seen_contextvars.append(dict(structlog.contextvars.get_contextvars()))
    if request.GET.get("fail"):
        raise RuntimeError("synthetic failure")
    return HttpResponse("body", status=int(request.GET.get("status", "200")))


share_patterns = [
    path("shared/<str:token>/", share_view),
    path("shared/<str:token>/sidebar/", share_view),
    path("shared/<str:token>/traces/<str:trace_id>/", share_view),
]

urlpatterns = [
    path("tracer/", include(share_patterns)),
    path("ordinary/<str:token>/", share_view),
    path("agentcc/managed-credits/checkout/<str:token>/", share_view),
]


# --- the shared rule -------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        (SHARE, REDACTED),
        ("/tracer/shared/" + BEARER, "/tracer/shared/[redacted]"),
        (SHARE + "sidebar/", REDACTED + "sidebar/"),
        (
            SHARE + "traces/" + TRACE_ID + "/",
            REDACTED + "traces/" + TRACE_ID + "/",
        ),
        (SHARE + "?status=403", REDACTED + "?status=403"),
        (
            "http://testserver" + SHARE + "?x=1",
            "http://testserver" + REDACTED + "?x=1",
        ),
        ("GET " + SHARE + " HTTP/1.1", "GET " + REDACTED + " HTTP/1.1"),
        ("/mounted" + SHARE, "/mounted" + REDACTED),
        (SPA_REFERER, "https://app.example.test/shared/[redacted]?tab=spans"),
        ("/shared/" + BEARER, "/shared/[redacted]"),
        (
            "/login/?next=%2Fshared%2F" + BEARER + "%2F",
            "/login/?next=%2Fshared%2F[redacted]%2F",
        ),
        (
            "/login/?next=%2Ftracer%2Fshared%2F" + BEARER,
            "/login/?next=%2Ftracer%2Fshared%2F[redacted]",
        ),
    ],
)
def test_share_path_rule(text, expected):
    from tfc.logging.share_paths import redact_share_path

    assert redact_share_path(text) == expected
    assert redact_share_path(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "/tracer/trace/" + BEARER + "/",
        "/ordinary/" + BEARER + "/",
        "/model-hub/shared/" + BEARER + "/",
        "https://app.example.test/dashboard/shared/" + BEARER,
        "",
    ],
)
def test_other_routes_are_unchanged(text):
    from tfc.logging.share_paths import redact_share_path

    assert redact_share_path(text) is text
    assert redact_share_path(None) is None


# --- real requests through the deployed middleware -------------------------


class Recorder(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class RecordedSpans:
    """A recording SDK span standing in for the instrumentor's server span."""

    def __init__(self, route):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        # Attributes the Django instrumentor records before any middleware.
        self.span = provider.get_tracer(__name__).start_span(
            "GET",
            attributes={
                "http.url": "http://testserver" + route,
                "http.target": route,
                "url.full": "http://testserver" + route,
                "url.path": route.partition("?")[0],
            },
        )

    def finished(self):
        self.span.end()
        (span,) = self.exporter.get_finished_spans()
        return span


def drive(route, *, urlconf=__name__, query=None, script_name="", **headers):
    """Request route; return every request-path sink's output."""
    seen_contextvars.clear()
    request_logger = logging.getLogger("django.request")
    recorder = Recorder()
    request_logger.addHandler(recorder)
    spans = RecordedSpans(route)
    try:
        with (
            override_settings(
                ROOT_URLCONF=urlconf,
                MIDDLEWARE=DEPLOYED,
                DEBUG=False,
                APPEND_SLASH=True,
                ALLOWED_HOSTS=["testserver"],
                SECURE_SSL_REDIRECT=False,
            ),
            mock.patch("opentelemetry.trace.get_current_span", return_value=spans.span),
            structlog.testing.capture_logs() as events,
        ):
            client = Client(raise_request_exception=False)
            response = client.get(
                route, query or {}, SCRIPT_NAME=script_name, **headers
            )
    finally:
        request_logger.removeHandler(recorder)
    return SimpleNamespace(
        response=response,
        events=events,
        request_events=[e for e in events if e["event"] in REQUEST_EVENTS],
        auth_failures=[e for e in events if str(e["event"]).startswith("Auth fail")],
        request_records=recorder.records,
        contextvars=list(seen_contextvars),
        span=spans.finished(),
    )


def assert_no_bearer(out):
    assert BEARER not in repr(out.events)
    for record in out.request_records:
        assert BEARER not in record.getMessage()
        assert BEARER not in repr(record.args)
    assert BEARER not in repr(out.contextvars)
    assert BEARER not in out.span.name
    assert BEARER not in repr(dict(out.span.attributes))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "shape, route, query, status",
    [
        ("public", SHARE, None, 200),
        ("missing", SHARE, {"status": "404"}, 404),
        ("restricted-anonymous", SHARE, {"status": "401"}, 401),
        ("restricted-denied", SHARE, {"status": "403"}, 403),
        ("revoked", SHARE, {"status": "410"}, 410),
        ("sidebar", SHARE + "sidebar/", {"status": "403"}, 403),
        ("trace", SHARE + "traces/" + TRACE_ID + "/", {"status": "401"}, 401),
        ("unslashed", SHARE.rstrip("/"), None, 301),
        ("failed", SHARE, {"fail": "1"}, 500),
    ],
)
def test_share_requests_emit_no_bearer(shape, route, query, status):
    out = drive(
        route,
        query=query,
        HTTP_REFERER=SPA_REFERER,
        HTTP_ORIGIN="https://app.example.test",
    )
    assert out.response.status_code == status
    assert_no_bearer(out)

    names = [event["event"] for event in out.request_events]
    assert names[0] == "request_started"
    for event in out.request_events:
        assert "/tracer/shared/[redacted]" in event["request"], shape
    if status in (401, 403):
        (warning,) = out.auth_failures
        assert "Auth failure: /tracer/shared/[redacted]/" in warning["event"]
    if status >= 400:
        assert out.request_records, shape
    if out.contextvars:
        (bound,) = out.contextvars
        assert bound["http_path"].startswith("/tracer/shared/[redacted]")
    attributes = dict(out.span.attributes)
    assert attributes["http.route"].startswith("/tracer/shared/[redacted]")
    assert "/tracer/shared/[redacted]" in attributes["http.url"]
    assert attributes["http.target"].startswith("/tracer/shared/[redacted]")
    assert attributes["url.full"].startswith("http://testserver/tracer/shared/[redac")
    assert (
        "https://app.example.test/shared/[redacted]?tab=spans"
        in (attributes["http.request.headers"])
    )
    if shape == "trace":
        assert TRACE_ID in attributes["http.route"]


@pytest.mark.django_db
def test_real_resolver_route_emits_no_bearer():
    out = drive(SHARE, urlconf="tfc.urls", HTTP_REFERER=SPA_REFERER)
    assert out.response.status_code == 404
    assert_no_bearer(out)
    assert out.request_events
    assert out.request_records


@pytest.mark.django_db
def test_mounted_share_request_events():
    out = drive(SHARE, script_name="/mounted")
    assert out.response.status_code == 200
    assert_no_bearer(out)
    for event in out.request_events:
        assert event["request"] == "GET /mounted" + REDACTED


@pytest.mark.django_db
def test_unrelated_request_paths_are_unchanged():
    route = "/ordinary/" + BEARER + "/"
    referer = "https://app.example.test/dashboard/" + BEARER
    out = drive(route, query={"status": "403"}, HTTP_REFERER=referer)
    assert out.response.status_code == 403
    assert [event["request"] for event in out.request_events] == [
        "GET " + route + "?status=403"
    ] * 2
    (warning,) = out.auth_failures
    assert "Auth failure: " + route + " " in warning["event"]
    (bound,) = out.contextvars
    assert bound["http_path"] == route
    attributes = dict(out.span.attributes)
    assert attributes["http.route"] == route
    assert attributes["http.url"] == "http://testserver" + route + "?status=403"
    assert attributes["http.target"] == route
    assert referer in attributes["http.request.headers"]


@pytest.mark.django_db
def test_checkout_redaction_still_applies_with_share_referer():
    route = "/agentcc/managed-credits/checkout/" + SESSION + "/"
    out = drive(route, HTTP_REFERER=SPA_REFERER)
    assert out.response.status_code == 200
    assert SESSION not in repr(out.request_events)
    assert SESSION not in repr(out.contextvars)
    for event in out.request_events:
        assert "/agentcc/managed-credits/checkout/[redacted]" in event["request"]
    attributes = dict(out.span.attributes)
    assert SESSION not in attributes["http.route"]
    assert SESSION not in attributes["http.url"]
    assert BEARER not in attributes["http.request.headers"]


# --- span naming hook -------------------------------------------------------


def test_span_name_hook_names_no_bearer():
    from tfc.telemetry.naming import django_request_hook, django_response_hook

    spans = RecordedSpans(SHARE)
    request = RequestFactory().get(SHARE)
    request.resolver_match = resolve(SHARE, urlconf="tfc.urls")
    django_request_hook(spans.span, request)
    django_response_hook(spans.span, request, HttpResponse(status=403))
    span = spans.finished()
    assert BEARER not in span.name
    assert span.name.startswith("GET /tracer/shared/[redacted]/")
    assert dict(span.attributes)["http.target"] == REDACTED


# --- access logs -----------------------------------------------------------


def delivered(name, emit):
    """Records as the access logger delivers them to its first handler."""
    logger = logging.getLogger(name)
    recorder = Recorder()
    saved = (logger.handlers[:], logger.propagate, logger.level)
    logger.handlers = [recorder]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    try:
        emit()
    finally:
        logger.handlers, logger.propagate, level = saved
        logger.setLevel(level)
    return recorder.records


def granian_request(route, qs=""):
    from granian.log import DEFAULT_ACCESSLOG_FMT, log_request_builder

    request = {
        "addr_remote": "127.0.0.1",
        "path": route,
        "qs": qs,
        "method": "GET",
        "scheme": "http",
        "protocol": "HTTP/1.1",
        "headers": lambda name: None,
    }
    log = log_request_builder(DEFAULT_ACCESSLOG_FMT)
    log(time.time(), time.perf_counter(), request, 403)


@pytest.mark.parametrize(
    "route, expected",
    [
        (SHARE, REDACTED),
        (SHARE + "traces/" + TRACE_ID + "/", REDACTED + "traces/" + TRACE_ID + "/"),
        ("/ordinary/" + BEARER + "/", "/ordinary/" + BEARER + "/"),
    ],
)
def test_granian_access_record_path(route, expected):
    (record,) = delivered("granian.access", lambda: granian_request(route, "x=1"))
    assert type(record.args) is dict
    assert record.args["path"] == expected
    assert record.args["status"] == 403
    if expected != route:
        assert BEARER not in str(record.args)
        assert BEARER not in record.getMessage()


@pytest.mark.parametrize("share", [True, False])
def test_runserver_access_record_request_line(share):
    route = SHARE if share else "/ordinary/" + BEARER + "/"
    line = "GET " + route + "?status=403 HTTP/1.1"
    (record,) = delivered(
        "django.server",
        lambda: logging.getLogger("django.server").info(
            '"%s" %s %s', line, "403", "2", extra={"status_code": 403}
        ),
    )
    if share:
        assert record.args[0] == "GET " + REDACTED + "?status=403 HTTP/1.1"
        assert BEARER not in str(record.args)
    else:
        assert record.args[0] == line
    assert record.args[1:] == ("403", "2")


def test_checkout_access_record_still_redacted():
    route = "/agentcc/managed-credits/checkout/" + SESSION
    (record,) = delivered("granian.access", lambda: granian_request(route))
    assert record.args["path"] == "/agentcc/managed-credits/checkout/[redacted]"


# --- analytics and error reporting -----------------------------------------


@pytest.mark.parametrize("share", [True, False])
def test_posthog_api_request_path(share):
    from tfc.middleware.posthog_middleware import PostHogMiddleware

    route = SHARE if share else "/ordinary/" + BEARER + "/"
    request = RequestFactory().get(route, HTTP_REFERER=SPA_REFERER)
    request.user = SimpleNamespace(
        is_authenticated=True,
        id=1,
        email="viewer@example.test",
        organization=None,
        organization_id=None,
        default_workspace_id=None,
    )
    tracker = mock.Mock(is_enabled=True)
    middleware = PostHogMiddleware(lambda r: HttpResponse(status=403))
    middleware._tracker = tracker
    middleware._capture_api_event(request, HttpResponse(status=403), 1.0)
    properties = tracker.capture.call_args.kwargs["properties"]
    if share:
        assert properties["path"] == REDACTED
        assert BEARER not in repr(tracker.capture.call_args)
    else:
        assert properties["path"] == route


def sentry_event():
    return {
        "message": "synthetic error",
        "request": {
            "url": "http://testserver" + SHARE + "traces/" + TRACE_ID + "/",
            "method": "GET",
            "query_string": "status=403",
            "headers": {"Referer": SPA_REFERER, "Host": "testserver"},
        },
        "breadcrumbs": {
            "values": [{"message": "Forbidden: " + SHARE, "category": "x"}]
        },
        "transaction": "/tracer/shared/{token}/traces/{trace_id}/",
    }


def test_sentry_error_event_names_no_bearer():
    from tfc.logging.sentry import _get_before_send

    event = _get_before_send()(sentry_event(), {})
    assert BEARER not in repr(event)
    assert event["request"]["url"] == (
        "http://testserver" + REDACTED + "traces/" + TRACE_ID + "/"
    )
    assert event["request"]["headers"]["Referer"] == (
        "https://app.example.test/shared/[redacted]?tab=spans"
    )
    assert event["transaction"] == "/tracer/shared/{token}/traces/{trace_id}/"


def test_sentry_transaction_event_names_no_bearer():
    from tfc.logging.sentry import _before_send_transaction

    event = _before_send_transaction(sentry_event(), {})
    assert BEARER not in repr(event)
    assert REDACTED in event["request"]["url"]


def test_sentry_other_routes_are_unchanged():
    from tfc.logging.sentry import _before_send_transaction

    event = sentry_event()
    event["request"]["url"] = "http://testserver/ordinary/" + BEARER + "/"
    event["request"]["headers"]["Referer"] = "https://app.example.test/x"
    event["breadcrumbs"] = {"values": []}
    event = _before_send_transaction(event, {})
    assert event["request"]["url"] == "http://testserver/ordinary/" + BEARER + "/"
