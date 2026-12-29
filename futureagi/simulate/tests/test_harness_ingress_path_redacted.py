"""Requests to the hosted harness ingress route log and trace "[token]".

The ingress URL carries its token in the path. A request routed there records
that segment as "[token]" in the request events, in Django's request log line
and on the request span; the view itself still receives the token.
"""

import importlib
import logging

import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from rest_framework import status
from structlog.testing import capture_logs

from simulate.views import hosted_harness as ingress_views
from tfc.telemetry.naming import django_request_hook, django_response_hook

# Synthetic and url-safe. It is not a signed link, so the view refuses it.
INGRESS_TOKEN = "hx_7Qm2Lp9Vt4Rk8Zw1Nc6Yb3Jd0Sf5Gh"
INGRESS_ROUTE = "/simulate/api/harness/ingress/"
REDACTED_ROUTE = f"{INGRESS_ROUTE}[token]/"


class _MessageList(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.mark.django_db
@pytest.mark.parametrize(
    "target_path", ["", "v1/chat/completions"], ids=["root", "target-path"]
)
def test_ingress_request_logs_and_traces_only_the_placeholder(
    api_client, settings, monkeypatch, target_path
):
    # A module logger cached by an earlier test bypasses capture_logs, so the
    # request middleware gets a fresh one for this test.
    request_events = importlib.import_module("django_structlog.middlewares.request")
    monkeypatch.setattr(
        request_events, "logger", structlog.get_logger(request_events.__name__)
    )
    # An earlier test in this process can have run the Django instrumentation,
    # whose middleware makes its own span current. Leave it out, so the routed
    # request records onto this test's span.
    middleware = [
        name for name in settings.MIDDLEWARE if not name.startswith("opentelemetry.")
    ]
    settings.MIDDLEWARE = [
        *middleware,
        "tfc.telemetry.middleware.OTelContextMiddleware",
        "tfc.logging.middleware.CallbackRequestMiddleware",
    ]
    # The fields bound for the request are merged into every log line on the
    # route; read them while the routed view runs.
    bound = {}
    proxy = ingress_views.proxy_ingress_request

    def seeing_bound_fields(*args, **kwargs):
        bound.update(structlog.contextvars.get_contextvars())
        return proxy(*args, **kwargs)

    monkeypatch.setattr(ingress_views, "proxy_ingress_request", seeing_bound_fields)
    path = f"{INGRESS_ROUTE}{INGRESS_TOKEN}/{target_path}"
    redacted = f"{REDACTED_ROUTE}{target_path}"
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)
    django_lines = _MessageList()
    request_logger = logging.getLogger("django.request")
    request_logger.addHandler(django_lines)
    try:
        with capture_logs() as events:
            with tracer.start_as_current_span("request") as span:
                response = api_client.get(path)
                # The Django instrumentation calls these hooks to name the
                # request span; this test runs without it, so they get the
                # routed request here, before the span ends.
                request = response.wsgi_request
                django_request_hook(span, request)
                django_response_hook(span, request, response)
    finally:
        request_logger.removeHandler(django_lines)
        # The context middleware leaves the request's fields bound.
        structlog.contextvars.clear_contextvars()

    # The ingress view got the token unchanged and refused it.
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["error"] == "ingress_not_found"
    assert response.wsgi_request.resolver_match.kwargs["token"] == INGRESS_TOKEN
    # The request events from the structlog request middleware.
    assert f"GET {redacted}" in str(events)
    assert INGRESS_TOKEN not in str(events)
    # The request's bound log fields, which every log line on the route carries.
    assert bound["http_path"] == redacted
    assert INGRESS_TOKEN not in str(bound)
    # Django's own "Not Found: <path>" line.
    assert django_lines.messages
    assert [line for line in django_lines.messages if redacted in line]
    assert not [line for line in django_lines.messages if INGRESS_TOKEN in line]
    # The request span as exported.
    (recorded,) = exporter.get_finished_spans()
    attributes = dict(recorded.attributes or {})
    assert attributes["http.route"] == redacted
    assert str(attributes["http.url"]).endswith(redacted)
    assert attributes["http.target"] == redacted
    # The span name keeps only the first 47 characters of a longer path, so
    # a leak there would be the start of the token.
    assert recorded.name.startswith(f"GET {REDACTED_ROUTE}")
    assert INGRESS_TOKEN[:8] not in recorded.name
    assert INGRESS_TOKEN[:8] not in str(attributes)
