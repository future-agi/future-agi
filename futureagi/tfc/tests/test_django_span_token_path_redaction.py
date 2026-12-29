"""Django server spans redact capability-link token paths in all URL attributes."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import structlog
from django.conf import settings as django_settings
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from opentelemetry import trace
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import SpanKind

from tfc.telemetry import config as telemetry_config
from tfc.telemetry.middleware import OTelContextMiddleware
from tfc.telemetry.naming import django_request_hook, django_response_hook
from tfc.telemetry.span_redaction import (
    TokenPathRedactingSpanExporter,
    TokenPathRedactingSpanProcessor,
    redact_span_token_paths,
)

UID = "NWYxZThhM2ItN2Q2Yy00ZTJmLTlhMWItMGMzZDVlN2Y5YTFi"
ACTIVATE_TOKEN = "c9k2t1-5f1e8a3b7d6c4e2f9a1b0c3d"
RESET_TOKEN = "gAAAAABnSyntheticResetValue_x-Yz0123456789abcdef=="
INVITE_TOKEN = "d0m3q8-0a1b2c3d4e5f60718293a4b5"
SHARE_TOKEN = "q7Vb2kXo9TzR4mWn8sLc1yHd6pEa3uJf0gKi5tNw"
INGRESS_TOKEN = "hx_3fK9aQ2mZ7rT1vB8nL4cW6yE0pD5sG"

TOKEN_ROUTES = [
    (
        "get",
        f"/accounts/activate/{UID}/{ACTIVATE_TOKEN}/",
        ACTIVATE_TOKEN,
        f"/accounts/activate/{UID}/[token]/",
    ),
    (
        "post",
        f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/",
        RESET_TOKEN,
        f"/accounts/password-reset-confirm/{UID}/[token]/",
    ),
    (
        "get",
        f"/accounts/accept-invitation/{UID}/{INVITE_TOKEN}/",
        INVITE_TOKEN,
        f"/accounts/accept-invitation/{UID}/[token]/",
    ),
    (
        "get",
        f"/tracer/shared/{SHARE_TOKEN}/",
        SHARE_TOKEN,
        "/tracer/shared/[token]/",
    ),
    (
        "get",
        f"/tracer/shared/{SHARE_TOKEN}/sidebar/",
        SHARE_TOKEN,
        "/tracer/shared/[token]/sidebar/",
    ),
    (
        "get",
        f"/simulate/api/harness/ingress/{INGRESS_TOKEN}/v1/chat/completions",
        INGRESS_TOKEN,
        "/simulate/api/harness/ingress/[token]/v1/chat/completions",
    ),
]

TOKEN_ROUTE_IDS = [
    "activate",
    "password-reset-confirm",
    "accept-invitation",
    "shared-trace",
    "shared-trace-sidebar",
    "harness-ingress",
]


def _assert_span_has_no_raw_token(span: ReadableSpan, token: str) -> None:
    attrs = dict(span.attributes or {})
    events = [(e.name, dict(e.attributes or {})) for e in span.events]
    rendered = repr((span.name, attrs, events))
    assert token not in rendered, rendered
    assert token[:8] not in rendered, rendered


@contextmanager
def _instrumented_django_exporter(
    monkeypatch,
    *,
    use_hooks: bool = True,
    include_context_middleware: bool = True,
) -> Iterator[InMemorySpanExporter]:
    monkeypatch.delenv("OTEL_PYTHON_DJANGO_INSTRUMENT", raising=False)
    monkeypatch.delenv("OTEL_PYTHON_DJANGO_EXCLUDED_URLS", raising=False)
    monkeypatch.delenv("OTEL_PYTHON_EXCLUDED_URLS", raising=False)

    instrumentor = DjangoInstrumentor()
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    real_provider = trace.get_tracer_provider()
    if was_instrumented:
        instrumentor.uninstrument()

    middleware = [
        name
        for name in django_settings.MIDDLEWARE
        if not name.startswith("opentelemetry.")
    ]
    if (
        include_context_middleware
        and "tfc.telemetry.middleware.OTelContextMiddleware" not in middleware
    ):
        middleware.append("tfc.telemetry.middleware.OTelContextMiddleware")

    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(
        SimpleSpanProcessor(TokenPathRedactingSpanExporter(exporter))
    )
    try:
        with override_settings(MIDDLEWARE=middleware):
            instrumentor.instrument(
                tracer_provider=provider,
                is_sql_commentor_enabled=False,
                request_hook=django_request_hook if use_hooks else None,
                response_hook=django_response_hook if use_hooks else None,
            )
            try:
                yield exporter
            finally:
                instrumentor.uninstrument()
                structlog.contextvars.clear_contextvars()
    finally:
        if was_instrumented:
            instrumentor.instrument(
                tracer_provider=real_provider,
                request_hook=django_request_hook,
                response_hook=django_response_hook,
            )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method, path, token, redacted", TOKEN_ROUTES, ids=TOKEN_ROUTE_IDS
)
def test_django_instrumented_server_spans_redact_all_token_paths(
    api_client, monkeypatch, method, path, token, redacted
):
    referer = f"https://app.example.com{path}?next=1"
    with _instrumented_django_exporter(
        monkeypatch, use_hooks=True, include_context_middleware=True
    ) as exporter:
        if method == "post":
            api_client.post(
                path,
                {"new_password": "Synthetic-1a!", "repeat_password": "Synthetic-1a!"},
                format="json",
                HTTP_REFERER=referer,
            )
        else:
            api_client.get(path, HTTP_REFERER=referer)

    spans = exporter.get_finished_spans()
    server_spans = [span for span in spans if span.kind == SpanKind.SERVER]
    assert len(server_spans) == 1, [span.name for span in spans]
    for span in spans:
        _assert_span_has_no_raw_token(span, token)

    attrs = dict(server_spans[0].attributes or {})
    assert "http.route" in attrs
    assert attrs["http.target"] == redacted
    assert attrs["url.path"] == redacted
    assert str(attrs["http.url"]).endswith(redacted)
    assert str(attrs["url.full"]).endswith(redacted)
    headers = json.loads(str(attrs["http.request.headers"]))
    assert headers["referer"] == f"https://app.example.com{redacted}"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method, path, token, redacted", TOKEN_ROUTES, ids=TOKEN_ROUTE_IDS
)
def test_django_instrumentor_without_hooks_still_exports_redacted_spans(
    api_client, monkeypatch, method, path, token, redacted
):
    with _instrumented_django_exporter(
        monkeypatch, use_hooks=False, include_context_middleware=False
    ) as exporter:
        if method == "post":
            api_client.post(path, {}, format="json")
        else:
            api_client.get(path)

    spans = exporter.get_finished_spans()
    server_spans = [span for span in spans if span.kind == SpanKind.SERVER]
    assert len(server_spans) == 1, [span.name for span in spans]
    for span in spans:
        _assert_span_has_no_raw_token(span, token)

    attrs = dict(server_spans[0].attributes or {})
    url_attrs = {
        k: v
        for k, v in attrs.items()
        if k in {"http.url", "http.target", "url.full", "url.path"}
    }
    assert url_attrs, attrs
    assert any(redacted in str(val) for val in url_attrs.values()), url_attrs


@pytest.mark.django_db
def test_django_instrumented_unmatched_404_token_path_is_redacted(
    api_client, monkeypatch
):
    path = f"/tracer/shared/{SHARE_TOKEN}/missing-subpath/"
    redacted = "/tracer/shared/[token]/missing-subpath/"
    with _instrumented_django_exporter(
        monkeypatch, use_hooks=True, include_context_middleware=False
    ) as exporter:
        response = api_client.get(path)

    assert response.status_code == 404
    spans = exporter.get_finished_spans()
    server_spans = [span for span in spans if span.kind == SpanKind.SERVER]
    assert len(server_spans) == 1, [span.name for span in spans]
    for span in spans:
        _assert_span_has_no_raw_token(span, SHARE_TOKEN)

    attrs = dict(server_spans[0].attributes or {})
    url_attrs = {
        k: v
        for k, v in attrs.items()
        if k in {"http.url", "http.target", "url.full", "url.path"}
    }
    assert url_attrs, attrs
    assert any(redacted in str(val) for val in url_attrs.values()), url_attrs


@pytest.mark.parametrize("wrapper_kind", ["exporter", "processor"])
@pytest.mark.parametrize(
    "method, path, token, redacted", TOKEN_ROUTES, ids=TOKEN_ROUTE_IDS
)
def test_span_redaction_scrubs_legacy_new_semconv_headers_events_and_name(
    wrapper_kind, method, path, token, redacted
):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    if wrapper_kind == "exporter":
        provider.add_span_processor(
            SimpleSpanProcessor(TokenPathRedactingSpanExporter(exporter))
        )
    else:
        provider.add_span_processor(
            TokenPathRedactingSpanProcessor(SimpleSpanProcessor(exporter))
        )
    tracer = provider.get_tracer(__name__)
    full_url = f"https://app.example.com{path}?foo=1"
    redacted_full = f"https://app.example.com{redacted}?foo=1"

    with tracer.start_as_current_span(f"{method.upper()} {path}") as span:
        span.set_attribute("http.url", full_url)
        span.set_attribute("http.target", path)
        span.set_attribute("http.route", path)
        span.set_attribute("url.full", full_url)
        span.set_attribute("url.path", path)
        span.set_attribute("url.original", full_url)
        span.set_attribute("http.referer", full_url)
        span.set_attribute("http.request.header.referer", (full_url,))
        span.set_attribute("http.response.header.location", (path,))
        span.add_event(f"redirect {path}", {"url.full": full_url})

    (recorded,) = exporter.get_finished_spans()
    _assert_span_has_no_raw_token(recorded, token)
    attrs = dict(recorded.attributes or {})
    assert recorded.name == f"{method.upper()} {redacted}"
    assert attrs["http.url"] == redacted_full
    assert attrs["http.target"] == redacted
    assert attrs["http.route"] == redacted
    assert attrs["url.full"] == redacted_full
    assert attrs["url.path"] == redacted
    assert attrs["url.original"] == redacted_full
    assert attrs["http.referer"] == redacted_full
    assert attrs["http.request.header.referer"] == (redacted_full,)
    assert attrs["http.response.header.location"] == (redacted,)
    assert recorded.events[0].name == f"redirect {redacted}"
    assert dict(recorded.events[0].attributes or {})["url.full"] == redacted_full


def test_ordinary_span_is_returned_unchanged():
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer(__name__).start_as_current_span(
        "GET /tracer/shared-links/"
    ) as span:
        span.set_attribute("http.url", "https://app.example.com/tracer/shared-links/")
        span.set_attribute("url.path", "/tracer/shared-links/")

    (original,) = exporter.get_finished_spans()
    assert redact_span_token_paths(original) is original


def test_init_telemetry_wraps_exporter_with_token_path_redaction(monkeypatch):
    memory_exporter = InMemorySpanExporter()
    monkeypatch.setattr(telemetry_config, "OTEL_ENABLED", True)
    monkeypatch.setattr(telemetry_config, "_initialized", False)
    monkeypatch.setattr(telemetry_config, "_tracer_provider", None)
    monkeypatch.setattr(telemetry_config, "_get_sampler", lambda: ALWAYS_ON)
    monkeypatch.setattr(telemetry_config, "_create_exporter", lambda: memory_exporter)
    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)

    path = f"/accounts/activate/{UID}/{ACTIVATE_TOKEN}/"
    redacted = f"/accounts/activate/{UID}/[token]/"
    full_url = f"https://app.example.com{path}"

    provider = telemetry_config.init_telemetry(
        component="test-django", use_batch_processor=False
    )
    assert provider is not None
    with provider.get_tracer(__name__).start_as_current_span(f"GET {path}") as span:
        span.set_attribute("http.url", full_url)
        span.set_attribute("http.target", path)
        span.set_attribute("url.full", full_url)
        span.set_attribute("url.path", path)

    (recorded,) = memory_exporter.get_finished_spans()
    _assert_span_has_no_raw_token(recorded, ACTIVATE_TOKEN)
    attrs = dict(recorded.attributes or {})
    assert recorded.name == f"GET {redacted}"
    assert attrs["http.url"] == f"https://app.example.com{redacted}"
    assert attrs["http.target"] == redacted
    assert attrs["url.full"] == f"https://app.example.com{redacted}"
    assert attrs["url.path"] == redacted


def test_otel_context_middleware_redacts_referer_and_semconv_url_attributes():
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    path = f"/tracer/shared/{SHARE_TOKEN}/sidebar/"
    redacted = "/tracer/shared/[token]/sidebar/"
    referer = f"https://app.example.com/tracer/shared/{SHARE_TOKEN}/?tab=overview"
    request = RequestFactory().get(path, HTTP_REFERER=referer)

    structlog.contextvars.clear_contextvars()
    try:
        with provider.get_tracer(__name__).start_as_current_span("request"):
            OTelContextMiddleware(lambda req: HttpResponse())(request)
    finally:
        structlog.contextvars.clear_contextvars()

    (recorded,) = exporter.get_finished_spans()
    _assert_span_has_no_raw_token(recorded, SHARE_TOKEN)
    attrs = dict(recorded.attributes or {})
    assert attrs["http.route"] == redacted
    assert attrs["http.target"] == redacted
    assert attrs["url.path"] == redacted
    assert str(attrs["http.url"]).endswith(redacted)
    assert str(attrs["url.full"]).endswith(redacted)
    headers = json.loads(str(attrs["http.request.headers"]))
    assert headers["referer"] == "https://app.example.com/tracer/shared/[token]/"
