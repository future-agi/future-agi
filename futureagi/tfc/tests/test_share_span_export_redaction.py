"""A trace share bearer never leaves the process in an exported span.

The instrumentor's server span records the raw request target (span name,
http.url, url.full, url.path, http.target) before any middleware runs. A
request answered by an earlier middleware (a CORS preflight, the origin check,
schema readiness) never reaches OTelContextMiddleware, so the request hook and
the span export boundary redact the bearer for every route. Other routes are
unchanged and the checkout session redaction still applies.
"""

from unittest import mock

import pytest
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import include, path
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import Link, SpanContext, Status, StatusCode, TraceFlags

from tfc.settings.settings import MIDDLEWARE as DEPLOYED
from tfc.telemetry.config import build_span_processor
from tfc.telemetry.naming import django_request_hook
from tfc.telemetry.redaction import redact_span

pytestmark = pytest.mark.integration
BEARER = "synthetic-share-bearer-R4span0428xyz"
SESSION = "synthetic-share-span-session-0428"
SHARE = "/tracer/shared/" + BEARER + "/"
REDACTED = "/tracer/shared/[redacted]/"
URL = "http://testserver" + SHARE + "?tab=spans"
SPA = "https://app.example.test/shared/" + BEARER
CHECKOUT = "/agentcc/managed-credits/checkout/" + SESSION + "/"
ORDINARY = "/ordinary/" + BEARER + "/"


def share_view(request, token):
    return HttpResponse("body")


urlpatterns = [
    path("tracer/", include([path("shared/<str:token>/", share_view)])),
    path("ordinary/<str:token>/", share_view),
]


def bearing_span(route=SHARE, referer=SPA, **extra):
    url = "http://testserver" + route + "?tab=spans"
    link_context = SpanContext(1, 3, False, TraceFlags(1))
    return ReadableSpan(
        name="GET " + route,
        context=SpanContext(1, 2, False, TraceFlags(1)),
        attributes={
            "http.url": url,
            "url.full": url,
            "url.path": route,
            "http.target": route,
            "fi.paths": (route, "/ordinary/plain/"),
            "http.status_code": 403,
            **extra,
        },
        events=[
            Event(
                "exception",
                {
                    "exception.message": "Forbidden: " + route,
                    "exception.stacktrace": ("frame " + url, "frame two"),
                    "referer": referer,
                },
            )
        ],
        links=[Link(link_context, {"link.url": url})],
        status=Status(StatusCode.ERROR, "failed " + url),
    )


def test_export_boundary_redacts_share_bearer_everywhere():
    exported = redact_span(bearing_span())
    assert BEARER not in exported.name
    assert BEARER not in repr(dict(exported.attributes))
    assert BEARER not in repr([dict(e.attributes) for e in exported.events])
    assert BEARER not in repr([dict(link.attributes) for link in exported.links])
    assert BEARER not in exported.status.description

    assert exported.name == "GET " + REDACTED
    attributes = dict(exported.attributes)
    assert attributes["http.url"] == "http://testserver" + REDACTED + "?tab=spans"
    assert attributes["url.full"] == attributes["http.url"]
    assert attributes["url.path"] == REDACTED
    assert attributes["http.target"] == REDACTED
    assert attributes["fi.paths"] == (REDACTED, "/ordinary/plain/")
    assert attributes["http.status_code"] == 403
    (event,) = exported.events
    assert event.attributes["exception.message"] == "Forbidden: " + REDACTED
    assert event.attributes["referer"] == "https://app.example.test/shared/[redacted]"
    assert exported.status.status_code is StatusCode.ERROR
    assert exported.context.span_id == 2


def test_export_boundary_leaves_unrelated_spans_alone():
    span = bearing_span(ORDINARY, "https://app.example.test/dashboard/" + BEARER)
    assert redact_span(span) is span


def test_export_boundary_chains_with_checkout_redaction():
    span = bearing_span(CHECKOUT, **{"http.request.headers": "Referer: " + SPA})
    exported = redact_span(span)
    rendered = repr(
        (exported.name, dict(exported.attributes), exported.status.description)
    )
    assert SESSION not in rendered
    assert BEARER not in rendered
    assert "/agentcc/managed-credits/checkout/[redacted]" in rendered
    assert "https://app.example.test/shared/[redacted]" in rendered


def exported_spans(name, attributes, run):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(build_span_processor(exporter, False))
    span = provider.get_tracer(__name__).start_span(name, attributes=attributes)
    run(span)
    span.end()
    return exporter.get_finished_spans()


def raw_attributes(route):
    return {
        "http.url": "http://testserver" + route,
        "http.target": route,
        "url.full": "http://testserver" + route,
        "url.path": route,
    }


def test_exporting_processor_redacts_share_bearer():
    (span,) = exported_spans("GET " + SHARE, raw_attributes(SHARE), lambda s: None)
    assert BEARER not in span.name
    assert BEARER not in repr(dict(span.attributes))
    assert dict(span.attributes)["url.path"] == REDACTED


@pytest.mark.parametrize("route", [SHARE, ORDINARY])
def test_request_hook_redacts_every_url_attribute(route):
    request = RequestFactory().options(route)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span(
        "OPTIONS", attributes=raw_attributes(route)
    )
    django_request_hook(span, request)
    span.end()
    (span,) = exporter.get_finished_spans()
    attributes = dict(span.attributes)
    if route == SHARE:
        assert BEARER not in repr(attributes)
        assert attributes["http.url"] == "http://testserver" + REDACTED
        assert attributes["url.full"] == "http://testserver" + REDACTED
        assert attributes["url.path"] == REDACTED
        assert attributes["http.target"] == REDACTED
    else:
        assert attributes == raw_attributes(route)


@pytest.mark.django_db
@pytest.mark.parametrize("route", [SHARE, ORDINARY])
def test_preflight_short_circuited_before_otel_middleware(route):
    """CorsMiddleware answers the preflight; OTelContextMiddleware never runs."""
    headers = {
        "HTTP_ORIGIN": "https://app.example.test",
        "HTTP_ACCESS_CONTROL_REQUEST_METHOD": "GET",
    }
    responses = []

    def run(span):
        django_request_hook(span, RequestFactory().options(route, **headers))
        with (
            override_settings(
                ROOT_URLCONF=__name__,
                MIDDLEWARE=DEPLOYED,
                ALLOWED_HOSTS=["testserver"],
                SECURE_SSL_REDIRECT=False,
                CORS_ALLOW_ALL_ORIGINS=True,
            ),
            mock.patch("opentelemetry.trace.get_current_span", return_value=span),
            mock.patch(
                "tfc.telemetry.middleware.OTelContextMiddleware.__call__",
                side_effect=AssertionError("preflight reached OTel middleware"),
            ),
        ):
            responses.append(Client().options(route, **headers))

    (span,) = exported_spans("OPTIONS " + route, raw_attributes(route), run)
    (response,) = responses
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"]
    if route == SHARE:
        assert BEARER not in span.name
        assert BEARER not in repr(dict(span.attributes))
    else:
        assert span.name == "OPTIONS " + route
        assert dict(span.attributes)["http.url"] == "http://testserver" + route
