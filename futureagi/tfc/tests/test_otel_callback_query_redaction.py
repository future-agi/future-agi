"""Verify OTel Django hooks clear raw ``url.query`` on OAuth callback spans."""

import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from tfc.telemetry.naming import django_request_hook, django_response_hook

CALLBACK_CODE = "synthetic-oauth-code-9f8e7d"
CALLBACK_STATE = "synthetic-oauth-state-1a2b3c"
CALLBACK_QUERY = f"code={CALLBACK_CODE}&state={CALLBACK_STATE}"

CALLBACK_PATHS = [
    pytest.param("/saml2_auth/auth/callback/", id="auth0-canonical"),
    pytest.param("/saml2_auth/auth/callback.json", id="auth0-drf-suffix"),
    pytest.param("/saml2_auth/auth/callback", id="auth0-slashless"),
    pytest.param("/saml2_auth/github/callback/", id="github-canonical"),
    pytest.param("/saml2_auth/github/callback.json", id="github-drf-suffix"),
    pytest.param("/saml2_auth/github/callback", id="github-slashless"),
]


@pytest.mark.parametrize("callback_path", CALLBACK_PATHS)
def test_django_request_hook_clears_url_query_on_oauth_callbacks(callback_path):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)

    factory = RequestFactory()
    request = factory.get(f"{callback_path}?{CALLBACK_QUERY}")

    full_url = f"http://testserver{callback_path}?{CALLBACK_QUERY}"
    with tracer.start_as_current_span("GET") as span:
        # Simulate OTel HTTP stable semconv attributes populated by DjangoInstrumentor.
        span.set_attribute("http.target", f"{callback_path}?{CALLBACK_QUERY}")
        span.set_attribute("http.url", full_url)
        span.set_attribute("url.full", full_url)
        span.set_attribute("url.path", callback_path)
        span.set_attribute("url.query", CALLBACK_QUERY)
        django_request_hook(span, request)

    (finished,) = exporter.get_finished_spans()
    attrs = finished.attributes or {}

    assert attrs["url.query"] == ""
    assert attrs["http.target"] == callback_path
    assert attrs["url.path"] == callback_path
    assert attrs["http.url"] == f"http://testserver{callback_path}"
    assert attrs["url.full"] == f"http://testserver{callback_path}"
    assert attrs["http.query_params_count"] == 2
    for value in attrs.values():
        assert CALLBACK_CODE not in str(value)
        assert CALLBACK_STATE not in str(value)


def test_django_response_hook_clears_late_url_query_attribute():
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)

    factory = RequestFactory()
    callback_path = "/saml2_auth/github/callback/"
    request = factory.get(f"{callback_path}?{CALLBACK_QUERY}")

    with tracer.start_as_current_span("GET") as span:
        span.set_attribute("url.query", CALLBACK_QUERY)
        django_response_hook(span, request, HttpResponse(status=302))

    (finished,) = exporter.get_finished_spans()
    attrs = finished.attributes or {}

    assert attrs["url.query"] == ""
    for value in attrs.values():
        assert CALLBACK_CODE not in str(value)
        assert CALLBACK_STATE not in str(value)
