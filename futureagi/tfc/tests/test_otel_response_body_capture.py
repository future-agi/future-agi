"""Response bodies of routes excluded from body capture are not copied onto OTel spans."""

import json
from unittest.mock import MagicMock

import pytest
import structlog
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import RequestFactory

from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.telemetry.middleware import (
    SENSITIVE_BODY_PATH_PREFIXES,
    OTelContextMiddleware,
)

# Each prefix as a routed path: a "*" segment stands for an id.
ROUTED_PREFIXES = [
    prefix.replace("*", "6f1c2a9e") for prefix in SENSITIVE_BODY_PATH_PREFIXES
]
# The Langfuse-compatible ingestion endpoint, routed without a trailing slash.
LANGFUSE_INGESTION = "/api/public/ingestion"
# The single-span OTel ingest endpoint; its body is a JSON list of spans.
SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
# Original routes plus one path under every configured excluded prefix, so a
# prefix added later is covered for responses as well as requests.
EXCLUDED_PATHS = sorted(
    {"/saml2_auth/complete/", "/telemetry/register/", LANGFUSE_INGESTION}
    | {prefix.rstrip("/") + "/example/" for prefix in ROUTED_PREFIXES}
)


def _attributes(span):
    return dict(call.args for call in span.set_attribute.call_args_list)


def test_library_preflight_export_omits_search_query(settings):
    from django.test import Client
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )
    from opentelemetry.trace import SpanKind

    from tfc.settings.settings import MIDDLEWARE
    from tfc.telemetry.naming import django_request_hook, django_response_hook

    settings.MIDDLEWARE = list(MIDDLEWARE)
    settings.CORS_ALLOW_ALL_ORIGINS = True
    settings.SECURE_SSL_REDIRECT = False
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor = DjangoInstrumentor()
    assert not instrumentor.is_instrumented_by_opentelemetry
    instrumentor.instrument(
        tracer_provider=provider,
        request_hook=django_request_hook,
        response_hook=django_response_hook,
    )
    try:
        path = "/model-hub/skills/"
        marker = "synthetic-preflight-marker"
        origin = "https://client.example.test"
        response = Client().options(
            f"{path}?content_search={marker}",
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )
        assert response.status_code == 200
        assert response["Access-Control-Allow-Origin"] in (origin, "*")
        assert (
            "X-Request-ID" not in response
        )  # CORS returned before context enrichment.
        (span,) = [
            s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER
        ]
        for attribute in ("http.target", "http.url", "url.full"):
            assert span.attributes[attribute] == path
        assert span.attributes["url.query"] == "[REDACTED]"
        assert marker not in span.to_json()
    finally:
        instrumentor.uninstrument()
        provider.shutdown()


@pytest.mark.parametrize("status", [200, 400])
def test_file_search_never_records_query_or_response(settings, monkeypatch, status):
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "synthetic-file-search-marker"
    request = RequestFactory().get("/model-hub/skills/", {"content_search": marker})
    response = JsonResponse({"snippet": marker}, status=status)
    span = MagicMock()
    span.is_recording.return_value = True
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)

    assert OTelContextMiddleware(lambda req: response)(request) is response
    attributes = _attributes(span)
    assert attributes["http.status_code"] == status
    assert attributes["url.query"] == "[REDACTED]"
    assert "http.query_params" not in attributes
    assert "http.response.body" not in attributes
    assert marker not in str(span.set_attribute.call_args_list)


LIBRARY_SEARCH = "/model-hub/skills/search/"


@pytest.mark.parametrize("path", [LIBRARY_SEARCH, LIBRARY_SEARCH.rstrip("/")])
@pytest.mark.parametrize("status", [200, 400])
def test_library_search_records_no_body_query_or_response(
    settings, monkeypatch, path, status
):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "synthetic-library-search-marker"
    request = RequestFactory().post(
        f"{path}?search={marker}",
        data=json.dumps({"search": marker, "content_search": marker}),
        content_type="application/json",
    )
    response = JsonResponse({"snippet": marker}, status=status)
    span = MagicMock()
    span.is_recording.return_value = True
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)
    structlog.contextvars.clear_contextvars()
    try:
        assert OTelContextMiddleware(lambda req: response)(request) is response
        # Every log record of the request carries this bound context.
        bound = structlog.contextvars.get_contextvars()
    finally:
        structlog.contextvars.clear_contextvars()
    attributes = _attributes(span)
    assert attributes["http.status_code"] == status
    assert attributes["url.query"] == "[REDACTED]"
    for name in ("http.request.body", "http.response.body", "http.query_params"):
        assert name not in attributes
    assert marker not in str(span.set_attribute.call_args_list)
    assert marker not in str(bound)
    # The request line in request_started, request_finished and request_failed.
    assert CallbackRequestMiddleware.format_request(request) == f"POST {path}"


@pytest.mark.parametrize(
    "path,private",
    [
        ("/model-hub/skills/", True),
        ("/model-hub/skills", True),
        ("/model-hub/skills/contexts/", False),
        ("/tracer/example/", False),
    ],
)
def test_name_search_query_is_dropped_only_on_the_library(
    settings, monkeypatch, path, private
):
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    marker = "synthetic-name-search-marker"
    request = RequestFactory().get(path, {"search": marker, "page": 1})
    response = JsonResponse({"result": "ordinary"})
    span = MagicMock()
    span.is_recording.return_value = True
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)
    try:
        OTelContextMiddleware(lambda req: response)(request)
    finally:
        structlog.contextvars.clear_contextvars()
    attributes = _attributes(span)
    assert (attributes.get("url.query") == "[REDACTED]") is private
    assert ("http.query_params" in attributes) is not private
    assert ("http.response.body" in attributes) is not private
    assert (marker in str(attributes)) is not private
    assert (marker in CallbackRequestMiddleware.format_request(request)) is not private


@pytest.mark.parametrize(
    "path,private",
    [
        (LIBRARY_SEARCH, True),
        ("/model-hub/skills/", True),
        ("/model-hub/skills/contexts/", False),
    ],
)
def test_instrumentation_hooks_scrub_library_urls(path, private):
    from tfc.telemetry.naming import django_request_hook, django_response_hook

    marker = "synthetic-hook-marker"
    request = RequestFactory().post(f"{path}?search={marker}")
    span = MagicMock()
    django_request_hook(span, request)
    django_response_hook(span, request, JsonResponse({}))
    attributes = _attributes(span)
    assert (attributes.get("url.query") == "[REDACTED]") is private
    if private:
        assert attributes["http.target"] == attributes["url.full"] == path
    assert marker not in str(attributes)


@pytest.mark.parametrize("path", EXCLUDED_PATHS)
@pytest.mark.parametrize(
    "capture_all,capture_errors", [(False, True), (True, False), (True, True)]
)
@pytest.mark.parametrize("status,kind", [(200, "json"), (400, "json"), (500, "text")])
def test_excluded_route_response_body_not_captured(
    settings, path, capture_all, capture_errors, status, kind
):
    settings.OTEL_CAPTURE_RESPONSE_BODY = capture_all
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = capture_errors
    marker = "SYNTHETIC_PRIVATE_CAPABILITY_RESPONSE"
    response = (
        JsonResponse({"result": marker}, status=status)
        if kind == "json"
        else HttpResponse(marker, status=status, content_type="text/plain")
    )
    request = RequestFactory().get(path)
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: response)._capture_response(
        span, request, response, 12.5
    )
    attributes = _attributes(span)
    assert "http.response.body" not in attributes
    assert marker not in str(attributes)
    assert attributes["http.status_code"] == status
    assert attributes["http.duration_ms"] == 12.5
    assert "http.response.headers" in attributes


@pytest.mark.parametrize(
    "capture_all,capture_errors,status,expected",
    [
        (False, False, 200, False),
        (False, True, 200, False),
        (True, False, 200, True),
        (True, True, 200, True),
        (False, True, 400, True),
        (True, False, 400, True),
    ],
)
def test_ordinary_response_obeys_capture_flags(
    settings, capture_all, capture_errors, status, expected
):
    settings.OTEL_CAPTURE_RESPONSE_BODY = capture_all
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = capture_errors
    response = JsonResponse({"result": "ordinary"}, status=status)
    request = RequestFactory().get("/health/")
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: response)._capture_response(
        span, request, response, 1.25
    )
    assert ("http.response.body" in _attributes(span)) is expected


@pytest.mark.parametrize(
    "path",
    ["/saml2_auth/stream/", LANGFUSE_INGESTION]
    + [p.rstrip("/") + "/stream/" for p in ROUTED_PREFIXES],
)
def test_excluded_route_streaming_response_not_consumed(settings, path):
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    response = StreamingHttpResponse(iter([b"SYNTHETIC_STREAM_CAPABILITY"]))
    request = RequestFactory().get(path)
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: response)._capture_response(
        span, request, response, 1
    )
    assert "http.response.body" not in _attributes(span)
    assert list(response.streaming_content) == [b"SYNTHETIC_STREAM_CAPABILITY"]


@pytest.mark.parametrize(
    "path,captured", [(LANGFUSE_INGESTION, False), ("/tracer/example/", True)]
)
def test_a_langfuse_ingestion_request_body_is_not_captured(settings, path, captured):
    """The live endpoint itself: its batch carries the raw trace input and output.
    An ordinary path, as a control, still has its body captured."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    marker = "SYNTHETIC_TRACE_INPUT"
    request = RequestFactory().post(
        path,
        data=json.dumps(
            {"batch": [{"type": "trace-create", "body": {"input": marker}}]}
        ),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: None)._capture_request(span, request)
    attributes = _attributes(span)
    assert attributes["http.route"] == path
    assert ("http.request.body" in attributes) is captured
    assert (marker in str(attributes)) is captured


@pytest.mark.parametrize(
    "path,body",
    [
        (
            "/simulate/agents/connect/",
            {
                "kind": "archive",
                "name": "Support",
                "env_values": {"DATABASE_URL": "postgres://u:p@h/db"},
            },
        ),
        (
            "/mcp/internal/tool-call/",
            {
                "tool_name": "connect_agent",
                "params": {"env_values": {"DATABASE_URL": "postgres://u:p@h/db"}},
            },
        ),
        (
            "/mcp/internal/tool-call/",
            {"params": {"a": {"b": {"c": {"d": {"x": "postgres://u:p@h/db"}}}}}},
        ),
        (
            "/tracer/example/",
            {"agent": {"env": {"DATABASE_URL": "postgres://u:p@h/db"}}},
        ),
    ],
)
def test_env_values_in_a_request_body_are_not_captured(settings, path, body):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    request = RequestFactory().post(
        path, data=json.dumps(body), content_type="application/json"
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: None)._capture_request(span, request)
    attributes = _attributes(span)
    assert "http.request.body" in attributes
    assert "postgres://u:p@h/db" not in str(attributes)


@pytest.mark.parametrize(
    "path",
    [
        "/model-hub/skills/webhooks/",
        "/model-hub/skills/webhooks",
        "/model-hub/skills/webhooks/6f1c2a9e-0000-4000-8000-000000000001/",
    ],
)
def test_skills_webhook_settings_bodies_are_never_captured(settings, path):
    """A create request carries a destination URL that can hold a receiver token,
    and its 201 response carries the one-time signing secret. With every capture
    option on, neither body reaches a span."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    url_token = "SYNTHETIC_RECEIVER_URL_TOKEN"
    secret = "whsec_SYNTHETIC_SIGNING_SECRET"
    request = RequestFactory().post(
        path,
        data=json.dumps({"url": f"https://receiver.invalid/{url_token}?t={url_token}"}),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    response = JsonResponse(
        {"result": {"endpoint": {"id": "e1"}, "secret": secret}}, status=201
    )
    span = MagicMock()
    middleware = OTelContextMiddleware(lambda req: response)
    middleware._capture_request(span, request)
    middleware._capture_response(span, request, response, 3.0)
    attributes = _attributes(span)
    assert "http.request.body" not in attributes
    assert "http.response.body" not in attributes
    assert url_token not in str(attributes)
    assert secret not in str(attributes)
    assert attributes["http.status_code"] == 201


@pytest.mark.parametrize(
    "path,captured",
    [
        (SINGLE_SPAN_INGEST, False),
        (SINGLE_SPAN_INGEST.rstrip("/"), False),
        ("/tracer/example/", True),
    ],
)
def test_a_single_span_ingest_request_body_is_not_captured(settings, path, captured):
    """Its spans carry raw content and resource attributes, before PII redaction.
    The list body is not masked, so the path is excluded. An ordinary path, as a
    control, still has the same body captured."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    marker = "SYNTHETIC_SPAN_CONTENT"
    otel_span = {
        "attributes": {"input.value": marker},
        "resource": {"attributes": {"user.query": marker}},
    }
    request = RequestFactory().post(
        path, data=json.dumps([otel_span]), content_type="application/json"
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: None)._capture_request(span, request)
    attributes = _attributes(span)
    assert attributes["http.route"] == path
    assert ("http.request.body" in attributes) is captured
    assert (marker in str(attributes)) is captured
