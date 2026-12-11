"""Response bodies of routes excluded from body capture are not copied onto OTel spans."""

import json
import uuid
from unittest.mock import MagicMock

import pytest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import RequestFactory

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
# Change explanations: the collection and each saved explanation.
WHY_EXPLANATIONS = "/tracer/why/explanations/"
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
        ("/tracer/why/events/", True),
    ],
)
def test_a_change_explanation_request_body_is_not_captured(settings, path, captured):
    """Its scope filters carry values read from span attributes. Another Why
    route, as a control, still has the same body captured."""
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
