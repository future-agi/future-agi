"""OpenTelemetry request-hook URL and path masking on early Django responses.

Requests answered before ``OTelContextMiddleware`` runs (such as CORS
preflights or schema-readiness 503 responses) still export the span started by
``DjangoInstrumentor``. ``django_request_hook`` must overwrite ``http.target``,
``http.url``, ``url.path``, and ``url.full`` so exported span attributes never
carry a raw path token.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.test import Client, RequestFactory, override_settings
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.django.middleware.otel_middleware import (
    _DjangoMiddleware,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from tfc.schema_readiness import SchemaState
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE
from tfc.telemetry.naming import django_request_hook, django_response_hook

UID = "NWYxZThhM2ItN2Q2Yy00ZTJm"
ACTIVATE_TOKEN = "c9k2t1-5f1e8a3b7d6c4e2f9a1b0c3d"
RESET_TOKEN = "gAAAAABnSyntheticResetValue_x-Yz0123456789abcdef=="
INVITE_TOKEN = "d0m3q8-0a1b2c3d4e5f60718293a4b5"
SHARE_TOKEN = "q7Vb2kXo9TzR4mWn8sLc1yHd6pEa3uJf0gKi5tNw"
INGRESS_TOKEN = "hx_3fK9aQ2mZ7rT1vB8nL4cW6yE0pD5sG"

TOKEN_ROUTES = [
    pytest.param(
        f"/accounts/activate/{UID}/{ACTIVATE_TOKEN}/",
        f"/accounts/activate/{UID}/[token]/",
        ACTIVATE_TOKEN,
        id="activate",
    ),
    pytest.param(
        f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/",
        f"/accounts/password-reset-confirm/{UID}/[token]/",
        RESET_TOKEN,
        id="password-reset-confirm",
    ),
    pytest.param(
        f"/accounts/accept-invitation/{UID}/{INVITE_TOKEN}/",
        f"/accounts/accept-invitation/{UID}/[token]/",
        INVITE_TOKEN,
        id="accept-invitation",
    ),
    pytest.param(
        f"/tracer/shared/{SHARE_TOKEN}/sidebar/",
        "/tracer/shared/[token]/sidebar/",
        SHARE_TOKEN,
        id="shared-trace",
    ),
    pytest.param(
        f"/simulate/api/harness/ingress/{INGRESS_TOKEN}/v1/chat/completions",
        "/simulate/api/harness/ingress/[token]/v1/chat/completions",
        INGRESS_TOKEN,
        id="harness-ingress",
    ),
]

_DJANGO_MIDDLEWARE_ATTRS = (
    "_tracer",
    "_meter",
    "_excluded_urls",
    "_otel_request_hook",
    "_otel_response_hook",
    "_sem_conv_opt_in_mode",
    "_duration_histogram_old",
    "_duration_histogram_new",
    "_active_request_counter",
)


@contextmanager
def _instrumented_client(**setting_overrides):
    """Yield ``(client, exporter)`` with real ``DjangoInstrumentor`` active.

    Disables SQLCommenter so the shared pytest DB connection wrapper stays
    untouched, and restores all instrumentor and middleware state on exit.
    """
    instrumentor = DjangoInstrumentor()
    saved_state = {
        attr: getattr(_DjangoMiddleware, attr)
        for attr in _DJANGO_MIDDLEWARE_ATTRS
        if hasattr(_DjangoMiddleware, attr)
    }
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    middleware = [
        name for name in DEPLOYED_MIDDLEWARE if not name.startswith("opentelemetry.")
    ]
    overrides = {
        "MIDDLEWARE": middleware,
        "CORS_ALLOW_ALL_ORIGINS": False,
        "CORS_ALLOWED_ORIGINS": ["https://app.example.com"],
        **setting_overrides,
    }
    with override_settings(**overrides):
        if was_instrumented:
            instrumentor.uninstrument()
        instrumentor.instrument(
            tracer_provider=provider,
            is_sql_commentor_enabled=False,
            request_hook=django_request_hook,
            response_hook=django_response_hook,
        )
        try:
            yield Client(), exporter
        finally:
            instrumentor.uninstrument()
            for attr, value in saved_state.items():
                setattr(_DjangoMiddleware, attr, value)
            if was_instrumented:
                instrumentor._is_instrumented_by_opentelemetry = True
            provider.shutdown()


@pytest.mark.parametrize("path, redacted, token", TOKEN_ROUTES)
def test_cors_preflight_redacts_exported_span_url_attributes(path, redacted, token):
    """CORS preflight answered by CorsMiddleware never carries a token on the span."""
    with (
        _instrumented_client() as (client, exporter),
        patch(
            "tfc.telemetry.middleware.OTelContextMiddleware.__call__",
            side_effect=AssertionError("OTelContextMiddleware should not run"),
        ),
    ):
        response = client.options(
            path,
            HTTP_ORIGIN="https://app.example.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )

    assert response.status_code == 200
    assert response["Access-Control-Allow-Origin"] == "https://app.example.com"
    (recorded,) = exporter.get_finished_spans()
    attributes = dict(recorded.attributes or {})
    expected_url = f"http://testserver{redacted}"
    assert attributes["http.target"] == redacted
    assert attributes["http.url"] == expected_url
    assert attributes["url.path"] == redacted
    assert attributes["url.full"] == expected_url
    assert token not in str(attributes)
    assert token[:8] not in str(attributes)
    assert token[:8] not in recorded.name


def test_schema_readiness_503_redacts_exported_span_url_attributes():
    """Early 503 from SchemaReadinessMiddleware never exports a token or raw query."""
    path = f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/"
    redacted = f"/accounts/password-reset-confirm/{UID}/[token]/"
    with (
        _instrumented_client(STARTUP_SCHEMA_GUARD_ENABLED=True) as (client, exporter),
        patch(
            "tfc.middleware.schema_readiness.schema_readiness.check",
            return_value=SchemaState.PENDING,
        ),
        patch(
            "tfc.telemetry.middleware.OTelContextMiddleware.__call__",
            side_effect=AssertionError("OTelContextMiddleware should not run"),
        ),
    ):
        response = client.get(
            f"{path}?next=synthetic-query-secret",
            HTTP_ORIGIN="https://app.example.com",
        )

    assert response.status_code == 503
    (recorded,) = exporter.get_finished_spans()
    attributes = dict(recorded.attributes or {})
    expected_url = f"http://testserver{redacted}"
    assert attributes["http.target"] == redacted
    assert attributes["http.url"] == expected_url
    assert attributes["url.path"] == redacted
    assert attributes["url.full"] == expected_url
    assert RESET_TOKEN not in str(attributes)
    assert RESET_TOKEN[:8] not in recorded.name
    assert "synthetic-query-secret" not in str(attributes["http.url"])
    assert "synthetic-query-secret" not in str(attributes["url.full"])


def test_request_hook_overwrites_prepopulated_old_and_new_semconv_url_attributes():
    """Both old (http.target/http.url) and new (url.path/url.full) attrs are masked."""
    path = f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/"
    redacted = f"/accounts/password-reset-confirm/{UID}/[token]/"
    raw_url = f"http://testserver{path}?next=synthetic"
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)
    try:
        request = RequestFactory().get(f"{path}?next=synthetic")
        with tracer.start_as_current_span(
            "GET",
            attributes={
                "http.target": f"{path}?next=synthetic",
                "http.url": raw_url,
                "url.path": path,
                "url.full": raw_url,
            },
        ) as span:
            django_request_hook(span, request)
    finally:
        provider.shutdown()

    (recorded,) = exporter.get_finished_spans()
    attributes = dict(recorded.attributes or {})
    expected_url = f"http://testserver{redacted}"
    assert attributes["http.target"] == redacted
    assert attributes["http.url"] == expected_url
    assert attributes["url.path"] == redacted
    assert attributes["url.full"] == expected_url
    assert RESET_TOKEN not in str(attributes)


def test_request_hook_overwrites_url_attributes_when_host_is_disallowed():
    """A disallowed Host header falls back to the redacted path for URL attributes."""
    path = f"/accounts/activate/{UID}/{ACTIVATE_TOKEN}/"
    redacted = f"/accounts/activate/{UID}/[token]/"
    raw_url = f"http://disallowed.example{path}"
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)
    try:
        with override_settings(ALLOWED_HOSTS=["testserver"]):
            request = RequestFactory().get(path, HTTP_HOST="disallowed.example")
            with tracer.start_as_current_span(
                "GET",
                attributes={
                    "http.target": path,
                    "http.url": raw_url,
                    "url.path": path,
                    "url.full": raw_url,
                },
            ) as span:
                django_request_hook(span, request)
    finally:
        provider.shutdown()

    (recorded,) = exporter.get_finished_spans()
    attributes = dict(recorded.attributes or {})
    assert attributes["http.target"] == redacted
    assert attributes["http.url"] == redacted
    assert attributes["url.path"] == redacted
    assert attributes["url.full"] == redacted
    assert ACTIVATE_TOKEN not in str(attributes)


def test_request_hook_preserves_ordinary_paths_unchanged():
    """Non-token paths keep their path and URL intact across all four attributes."""
    with (
        _instrumented_client() as (client, exporter),
        patch(
            "tfc.telemetry.middleware.OTelContextMiddleware.__call__",
            side_effect=AssertionError("OTelContextMiddleware should not run"),
        ),
    ):
        response = client.options(
            "/accounts/login/",
            HTTP_ORIGIN="https://app.example.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )

    assert response.status_code == 200
    (recorded,) = exporter.get_finished_spans()
    attributes = dict(recorded.attributes or {})
    assert attributes["http.target"] == "/accounts/login/"
    assert attributes["http.url"] == "http://testserver/accounts/login/"
    assert attributes["url.path"] == "/accounts/login/"
    assert attributes["url.full"] == "http://testserver/accounts/login/"
