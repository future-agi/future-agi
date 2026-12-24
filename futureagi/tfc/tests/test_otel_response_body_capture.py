"""Response bodies of routes excluded from body capture are not copied onto OTel spans."""

import json
import uuid
from contextvars import copy_context
from unittest.mock import MagicMock, patch

import pytest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import RequestFactory
from django.urls import resolve
from structlog.contextvars import get_contextvars

from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.logging.sentry import _REDACTED, _scrub_event
from tfc.telemetry.middleware import (
    SENSITIVE_BODY_PATH_PREFIXES,
    SENSITIVE_BODY_PATHS,
    OTelContextMiddleware,
    is_sensitive_body_path,
)
from tfc.telemetry.naming import django_request_hook, django_response_hook

# Each prefix as a routed path: a "*" segment stands for an id.
ROUTED_PREFIXES = [
    prefix.replace("*", "6f1c2a9e") for prefix in SENSITIVE_BODY_PATH_PREFIXES
]
# The Langfuse-compatible ingestion endpoint, routed without a trailing slash.
LANGFUSE_INGESTION = "/api/public/ingestion"
# The single-span OTel ingest endpoint; its body is a JSON list of spans.
SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
# Change explanations: the collection and each saved explanation.
WHY_EXPLANATIONS = "/tracer/why/explanations/"
# The bulk create endpoints; their bodies hold lists of raw spans or traces.
BULK_SPAN_CREATE = "/tracer/observation-span/bulk_create/"
BULK_TRACE_CREATE = "/tracer/trace/bulk_create/"
# The collection paths a REST span or trace create posts to.
SPAN_COLLECTION = "/tracer/observation-span/"
TRACE_COLLECTION = "/tracer/trace/"
# The detail routes a REST update goes to: a span id is free text, a trace id a UUID.
TRACE_ID = "3f2b0c1e-5d6a-4b7c-8d9e-0f1a2b3c4d5e"
SPAN_ID = "span-555-0100-7788"
SPAN_DETAIL = f"{SPAN_COLLECTION}{SPAN_ID}/"
TRACE_DETAIL = f"{TRACE_COLLECTION}{TRACE_ID}/"
# Each detail route with and without the trailing slash, and with ".json".
DETAIL_FORMS = [
    form
    for detail in (SPAN_DETAIL, TRACE_DETAIL)
    for form in (detail, detail.rstrip("/"), detail.rstrip("/") + ".json")
]
# Original routes plus one path under every configured excluded prefix, so a
# prefix added later is covered for responses as well as requests.
EXCLUDED_PATHS = sorted(
    {
        "/saml2_auth/complete/",
        "/telemetry/register/",
        "/tracer/instant-eval/recent/",
        LANGFUSE_INGESTION,
    }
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
# Any parameter name: a misspelled one is refused with a 400, but its value is
# still the phrase the caller typed.
@pytest.mark.parametrize("name", ["content_search", "contentsearch", "Content_Search"])
def test_file_search_never_records_query_or_response(
    settings, monkeypatch, status, name
):
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "synthetic-file-search-marker"
    request = RequestFactory().get("/model-hub/skills/", {name: marker})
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


@pytest.mark.parametrize("script_name", ["", "/api"])
@pytest.mark.parametrize(
    "capture_all,capture_errors,status",
    [
        (True, False, 200),
        (True, True, 200),
        (True, False, 404),
        (True, True, 404),
        (False, True, 404),
        (True, False, 500),
        (True, True, 500),
        (False, True, 500),
    ],
)
def test_an_agent_step_detail_response_body_is_not_captured(
    settings, capture_all, capture_errors, status, script_name
):
    """The routed step detail: it carries the step's raw port payloads and its
    error message, and the builder polls it while the step runs. Every case
    has a capture flag that would otherwise record this response, served at
    the root and with Django mounted under a script prefix."""
    settings.OTEL_CAPTURE_RESPONSE_BODY = capture_all
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = capture_errors
    # The routed "graph-node-execution-detail" path.
    path = f"/agent-playground/executions/{uuid.uuid4()}/nodes/{uuid.uuid4()}/"
    marker = "SYNTHETIC_STEP_PAYLOAD"
    response = JsonResponse(
        {
            "result": {
                "status": "failed",
                "error_message": marker,
                "outputs": [{"port_key": "response", "payload": marker}],
            }
        },
        status=status,
    )
    request = RequestFactory(SCRIPT_NAME=script_name).get(path)
    # The full path carries the prefix; the route-relative path does not.
    assert request.path == script_name + path
    assert request.path_info == path
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: response)._capture_response(
        span, request, response, 3.5
    )
    attributes = _attributes(span)
    assert "http.response.body" not in attributes
    assert marker not in str(attributes)
    assert attributes["http.status_code"] == status


@pytest.mark.parametrize(
    "route,captured",
    [
        # The routed "graph-execution-detail" path.
        ("graphs/{graph}/executions/{execution}/", False),
        # Its "graph-execution-list" sibling, which lists runs without payloads.
        ("graphs/{graph}/executions/", True),
        # A graph version beside the runs.
        ("graphs/{graph}/versions/{version}/", True),
    ],
)
@pytest.mark.parametrize("script_name", ["", "/api"])
@pytest.mark.parametrize(
    "capture_all,capture_errors,status",
    [
        (True, False, 200),
        (True, True, 200),
        (True, False, 404),
        (True, True, 404),
        (False, True, 404),
        (True, False, 500),
        (True, True, 500),
        (False, True, 500),
    ],
)
def test_an_agent_run_poll_response_body_is_not_captured(
    settings, capture_all, capture_errors, status, script_name, route, captured
):
    """The routed run detail: it carries the run's input and output payloads and
    each step's error message, and the builder polls it while the run is in
    progress. Every case has a capture flag that would otherwise record this
    response, served at the root and with Django mounted under a script prefix.
    The run list and a graph version, as controls, still have it recorded."""
    settings.OTEL_CAPTURE_RESPONSE_BODY = capture_all
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = capture_errors
    path = "/agent-playground/" + route.format(
        graph=uuid.uuid4(), execution=uuid.uuid4(), version=uuid.uuid4()
    )
    marker = "SYNTHETIC_RUN_PAYLOAD"
    response = JsonResponse(
        {
            "result": {
                "status": "running",
                "input_payload": {"message": marker},
                "output_payload": None,
                "error_message": None,
                "nodes": [
                    {"node_execution": {"status": "failed", "error_message": marker}}
                ],
            }
        },
        status=status,
    )
    request = RequestFactory(SCRIPT_NAME=script_name).get(path)
    # The full path carries the prefix; the route-relative path does not.
    assert request.path == script_name + path
    assert request.path_info == path
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: response)._capture_response(
        span, request, response, 3.5
    )
    attributes = _attributes(span)
    assert ("http.response.body" in attributes) is captured
    assert (marker in str(attributes)) is captured
    assert attributes["http.status_code"] == status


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
    "path,captured",
    [
        (WHY_EXPLANATIONS, False),
        (WHY_EXPLANATIONS.rstrip("/"), False),
        (f"{WHY_EXPLANATIONS}6f1c2a9e-0000-4000-8000-000000000001/", False),
        ("/tracer/project/", True),
    ],
)
def test_a_change_explanation_request_body_is_not_captured(settings, path, captured):
    """Its scope filters carry values read from span attributes. A route outside
    the Insights namespace, as a control, still has the same body captured (every
    Why route is private, see tfc.utils.private_paths)."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    marker = "SYNTHETIC_FILTER_VALUE"
    body = {
        "metric": {"type": "system_metric", "id": "error_rate"},
        "scope": {"filters": [{"key": "attr:language", "op": "eq", "value": marker}]},
    }
    request = RequestFactory().post(
        path, data=json.dumps(body), content_type="application/json"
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


def _tool_call(params):
    """A JSON MCP tool call to ``list_skills``, as the stdio proxy posts it."""
    request = RequestFactory().post(
        "/mcp/internal/tool-call/",
        data=json.dumps({"tool_name": "list_skills", "params": params}),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    return request


def test_a_tool_call_search_phrase_is_not_in_the_request_body(settings):
    """The body is still captured, with the phrase masked by its key name."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    marker = "synthetic-tool-search-marker"
    span = MagicMock()
    OTelContextMiddleware(lambda req: None)._capture_request(
        span, _tool_call({"content_search": marker, "page_size": 5})
    )
    attributes = _attributes(span)
    assert json.loads(attributes["http.request.body"]) == {
        "tool_name": "list_skills",
        "params": {"content_search": "[REDACTED]", "page_size": 5},
    }
    assert marker not in str(attributes)


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("capture_request", [True, False])
@pytest.mark.parametrize("private", [True, False])
def test_a_tool_call_search_response_is_not_recorded(
    settings, monkeypatch, status, capture_request, private
):
    """The excerpts of a call that searched file text are private. The view may
    consume the body first (as the API framework does), so the check cannot read
    it at response time; a call with no phrase, as a control, is still recorded."""
    settings.OTEL_CAPTURE_REQUEST_BODY = capture_request
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "synthetic-tool-excerpt-marker"
    request = _tool_call({"content_search": marker} if private else {"tag": "x"})
    response = JsonResponse({"result": {"excerpt": marker}}, status=status)
    span = MagicMock()
    span.is_recording.return_value = True
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)

    def consume_body(req):
        req.read()
        return response

    assert OTelContextMiddleware(consume_body)(request) is response
    attributes = _attributes(span)
    assert attributes["http.status_code"] == status
    assert ("http.response.body" in attributes) is not private
    assert (marker in str(span.set_attribute.call_args_list)) is not private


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


@pytest.mark.parametrize(
    "path,captured",
    [
        (BULK_SPAN_CREATE, False),
        (BULK_SPAN_CREATE.rstrip("/"), False),
        (BULK_TRACE_CREATE, False),
        (BULK_TRACE_CREATE.rstrip("/"), False),
        (SPAN_COLLECTION, False),
        (SPAN_COLLECTION.rstrip("/"), False),
        ("/tracer/observation-span.json", False),
        (TRACE_COLLECTION, False),
        (TRACE_COLLECTION.rstrip("/"), False),
        # The other actions routed below a collection path are still captured.
        ("/tracer/observation-span/list_spans/", True),
        ("/tracer/trace/list_traces/", True),
        ("/tracer/trace-session/", True),
        ("/tracer/example/", True),
    ],
)
def test_a_span_or_trace_create_body_is_not_captured(settings, path, captured):
    """A bulk or REST create carries raw span and trace content, before PII
    redaction. Other paths, as controls, still have the same body captured."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    marker = "SYNTHETIC_SPAN_CONTENT"
    body = {
        "observation_spans": [{"input": marker, "span_attributes": {"q": marker}}],
        "traces": [{"input": marker, "output": marker}],
        "input": marker,
    }
    request = RequestFactory().post(
        path, data=json.dumps(body), content_type="application/json"
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: None)._capture_request(span, request)
    attributes = _attributes(span)
    assert attributes["http.route"] == path
    assert ("http.request.body" in attributes) is captured
    assert (marker in str(attributes)) is captured


@pytest.mark.parametrize(
    "path,excluded",
    [
        (SPAN_COLLECTION, True),
        (TRACE_COLLECTION, True),
        ("/tracer/observation-span/list_spans/", False),
        ("/tracer/trace/list_traces/", False),
    ],
)
def test_a_collection_error_response_body_is_not_captured(settings, path, excluded):
    """Only the collection path itself is excluded, for responses as well."""
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "SYNTHETIC_SPAN_CONTENT"
    response = JsonResponse({"result": marker}, status=400)
    request = RequestFactory().post(path)
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: response)._capture_response(
        span, request, response, 1.0
    )
    assert ("http.response.body" in _attributes(span)) is not excluded


@pytest.mark.parametrize(
    "url,matched",
    [
        (f"https://api.example.com{SPAN_COLLECTION}?page=2", True),
        (f"https://api.example.com{TRACE_COLLECTION}", True),
        (f"https://api.example.com{BULK_SPAN_CREATE}", True),
        ("https://api.example.com/tracer/observation-span/list_spans/", False),
        ("https://api.example.com/tracer/trace-session/", False),
    ],
)
def test_a_full_url_of_a_create_path_is_found(url, matched):
    """Sentry reads the same patterns with ``search`` over a full URL."""
    assert any(pattern.search(url) for pattern in SENSITIVE_BODY_PATHS) is matched


def test_span_update_hooks_and_request_log_record_the_detail_route():
    request = RequestFactory().patch(SPAN_DETAIL)
    span = MagicMock()
    django_request_hook(span, request)
    request.resolver_match = resolve(request.path_info)
    django_response_hook(span, request, HttpResponse(status=200))

    route = f"{SPAN_COLLECTION}:id/"
    assert _attributes(span)["http.target"] == route
    span.update_name.assert_called_once_with(
        f"PATCH {route} → ObservationSpanView.partial_update"
    )
    assert CallbackRequestMiddleware.format_request(request) == f"PATCH {route}"


def _captured_exchange(method, path, marker, *, prefix=""):
    """The span attributes for a JSON ``method`` request to ``path`` carrying
    ``marker``, and for its JSON error answer echoing it."""
    body = json.dumps({"input": marker, "output": marker})
    request = RequestFactory(SCRIPT_NAME=prefix).generic(
        method, path, body, "application/json"
    )
    request.user = MagicMock(is_authenticated=False)
    response = JsonResponse({"input": marker}, status=400)
    span = MagicMock()
    context = {}

    def respond(req):
        context.update(get_contextvars())
        return response

    with patch("opentelemetry.trace.get_current_span", return_value=span):
        copy_context().run(OTelContextMiddleware(respond), request)
    return _attributes(span), context


@pytest.mark.parametrize("leading", ["", "%23", "%3F"], ids=["text", "hash", "query"])
def test_mounted_span_update_masks_path_and_bodies(settings, leading):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "SYNTHETIC_BODY"
    path = f"{SPAN_COLLECTION}{leading}{SPAN_ID}/"
    attributes, context = _captured_exchange("PATCH", path, marker, prefix="/api")
    route = f"/api{SPAN_COLLECTION}:id/"
    assert attributes["http.route"] == context["http_path"] == route
    assert attributes["http.url"].endswith(route)
    assert SPAN_ID not in str(attributes) and SPAN_ID not in str(context)
    assert "http.request.body" not in attributes
    assert "http.response.body" not in attributes
    assert marker not in str(attributes)
    request = RequestFactory(SCRIPT_NAME="/api").patch(path)
    assert resolve(request.path_info).kwargs["pk"].endswith(SPAN_ID)
    assert CallbackRequestMiddleware.format_request(request) == f"PATCH {route}"


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
@pytest.mark.parametrize("path", DETAIL_FORMS)
def test_a_span_or_trace_update_body_is_not_captured(settings, method, path):
    """A detail update carries raw span or trace content, as a create does."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "SYNTHETIC_SPAN_CONTENT"
    attributes, context = _captured_exchange(method, path, marker)
    collection = path.split("/")[2]
    route = f"/tracer/{collection}/:id/"
    assert attributes["http.route"] == context["http_path"] == route
    assert attributes["http.url"].endswith(route)
    for identifier in (SPAN_ID, TRACE_ID):
        assert identifier not in str(attributes)
        assert identifier not in str(context)
    assert "http.request.body" not in attributes
    assert "http.response.body" not in attributes
    assert marker not in str(attributes)


@pytest.mark.parametrize(
    "method,path",
    [
        # A detail read keeps its own capture rules.
        ("GET", SPAN_DETAIL),
        ("GET", TRACE_DETAIL),
        ("POST", "/tracer/observation-span/list_spans/"),
        ("GET", "/tracer/observation-span/list_spans/"),
        ("POST", "/tracer/trace/list_traces/"),
        ("POST", "/tracer/trace-session/"),
        ("GET", "/tracer/trace-session/"),
        # A trace action, or a segment no UUID could be, is not a trace id.
        ("PATCH", "/tracer/trace/list_traces/"),
        ("PUT", "/tracer/trace/deadbeef/"),
    ],
)
def test_a_detail_read_or_an_action_body_is_still_captured(settings, method, path):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "SYNTHETIC_SPAN_CONTENT"
    attributes, context = _captured_exchange(method, path, marker)
    assert attributes["http.route"] == context["http_path"] == path
    assert marker in attributes["http.request.body"]
    assert marker in attributes["http.response.body"]


@pytest.mark.parametrize(
    "segment,matched",
    [
        (TRACE_ID, True),
        (TRACE_ID.upper(), True),
        (TRACE_ID.replace("-", ""), True),
        ("{" + TRACE_ID + "}", True),
        ("urn:uuid:" + TRACE_ID, True),
        # Action names, and hex too short or too long for a UUID, are not ids.
        ("list_traces", False),
        ("compare_traces", False),
        ("get_eval_names", False),
        ("deadbeef", False),
        (TRACE_ID + "0", False),
    ],
)
def test_only_a_uuid_shaped_segment_is_a_trace_id(segment, matched):
    """A trace id is a UUID: a segment the primary key accepts is one, an action
    name never is, whatever the method."""
    assert is_sensitive_body_path(f"{TRACE_COLLECTION}{segment}/", "PATCH") is matched


@pytest.mark.parametrize("path", [SPAN_DETAIL, TRACE_DETAIL])
def test_a_detail_path_counts_by_method_and_without_one(path):
    """A caller passing no method gets the method-bound paths too."""
    assert is_sensitive_body_path(path)
    assert is_sensitive_body_path(path, "patch")
    assert not is_sensitive_body_path(path, "GET")
    assert not is_sensitive_body_path(path, "POST")


def _sentry_request(method, path):
    """The request part of a Sentry event for ``path`` once scrubbed."""
    request = {
        "url": f"https://api.example.com{path}",
        "data": {"input": "SYNTHETIC_SPAN_CONTENT"},
    }
    if method is not None:
        request["method"] = method
    return _scrub_event({"request": request})["request"]


@pytest.mark.parametrize("method", ["PUT", "PATCH", None])
@pytest.mark.parametrize("path", DETAIL_FORMS)
def test_sentry_drops_a_span_or_trace_update_body(method, path):
    """Sentry reads the same method-bound patterns; an unknown method counts."""
    assert "data" not in _sentry_request(method, path)


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", SPAN_DETAIL),
        ("GET", TRACE_DETAIL),
        ("POST", "/tracer/observation-span/list_spans/"),
        ("GET", "/tracer/trace-session/"),
        ("PATCH", "/tracer/trace/list_traces/"),
    ],
)
def test_sentry_keeps_its_marker_for_a_detail_read_or_an_action(method, path):
    """As before: the body is replaced by the scrubber's marker, not dropped."""
    request = _sentry_request(method, path)
    assert request["data"] == _REDACTED
    assert request["method"] == method


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/tracer/observation-span/update-tags/"),
        ("POST", "/tracer/observation-span/update-tags"),
        ("PATCH", f"{TRACE_DETAIL}tags/"),
        ("PATCH", f"{TRACE_DETAIL}tags"),
    ],
)
def test_trace_and_span_tag_routes_omit_request_and_response_bodies(
    settings, method, path
):
    """Trace and span tag routes omit request/response bodies in OTel and Sentry."""
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "SYNTHETIC_TAG_BODY_CONTENT"
    attributes, _ = _captured_exchange(method, path, marker)
    assert "http.request.body" not in attributes
    assert "http.response.body" not in attributes
    assert marker not in str(attributes)
    assert "data" not in _sentry_request(method, path)


@pytest.mark.parametrize(
    "path",
    [
        "/model-hub/skills/search/",
        "/model-hub/skills/search",
    ],
)
def test_skills_search_route_omits_bodies_and_scrubs_query(settings, monkeypatch, path):
    """Skills POST search never records request/response bodies or query text."""
    from tfc.logging.middleware import CallbackRequestMiddleware
    from tfc.telemetry.naming import _scrub_library_url

    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
    marker = "SYNTHETIC_SKILL_SEARCH_PHRASE"
    attributes, _ = _captured_exchange("POST", path, marker)
    assert "http.request.body" not in attributes
    assert "http.response.body" not in attributes
    assert marker not in str(attributes)
    assert "data" not in _sentry_request("POST", path)

    request = RequestFactory().post(f"{path}?content_search={marker}")
    assert marker not in CallbackRequestMiddleware.format_request(request)

    span = MagicMock()
    _scrub_library_url(span, request)
    set_attrs = {
        call.args[0]: call.args[1] for call in span.set_attribute.call_args_list
    }
    assert set_attrs["url.query"] == "[REDACTED]"
    assert marker not in str(set_attrs)
