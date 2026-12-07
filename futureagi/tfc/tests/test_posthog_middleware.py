"""PostHog API request identity, correlation, and error properties."""

import json
import uuid
from contextvars import Context
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.views import exception_handler
from structlog.contextvars import get_contextvars

from accounts.authentication import custom_exception_handler
from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.middleware.cors_origin import OriginCheckMiddleware
from tfc.middleware.posthog_middleware import PostHogMiddleware
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE
from tfc.telemetry.middleware import OTelContextMiddleware

_PRIVATE = "private-message-sentinel"


def _authenticated_user():
    user_id = uuid.uuid4()
    return SimpleNamespace(
        id=user_id,
        pk=user_id,
        email="lead@example.com",
        is_authenticated=True,
        is_anonymous=False,
        organization=None,
        organization_id="org-1",
        default_workspace_id="ws-1",
    )


@pytest.fixture
def tracker(monkeypatch):
    tracker = Mock(is_enabled=True)
    monkeypatch.setattr(PostHogMiddleware, "tracker", tracker)
    monkeypatch.setattr("tfc.deployment_telemetry.events.record_request_event", Mock())
    return tracker


def _properties(tracker):
    tracker.capture.assert_called_once()
    event = tracker.capture.call_args.kwargs
    assert event["event_name"] == "api_request"
    assert _PRIVATE not in repr(event["properties"])
    return event["properties"]


def _authenticated_request():
    request = RequestFactory().get("/model-hub/datasets/", {"search": _PRIVATE})
    request.user = _authenticated_user()
    return request


def test_api_request_distinct_id_is_the_user_id_not_the_email(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    request = _authenticated_request()

    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: HttpResponse("ok"))
        middleware._tracker = PostHogTracker()
        middleware._capture_api_event(request, HttpResponse("ok"), 12.5, "request-1")

    client.return_value.capture.assert_called_once()
    call = client.return_value.capture.call_args
    assert call.args[0] == "api_request"
    assert call.kwargs["distinct_id"] == str(request.user.id)
    assert call.kwargs["distinct_id"] != request.user.email
    assert call.kwargs["groups"] == {"organization": "org-1", "workspace": "ws-1"}
    assert call.kwargs["properties"]["path"] == "/model-hub/datasets/"


@pytest.mark.parametrize("region", [None, "", "eu/west", "x" * 33, "EU-West-1", "US"])
def test_only_explicit_region_tokens_are_captured(
    monkeypatch, settings, tracker, region
):
    settings.REGION = "us"
    if region is None:
        monkeypatch.delenv("REGION", raising=False)
    else:
        monkeypatch.setenv("REGION", region)
    PostHogMiddleware(lambda r: HttpResponse())(_authenticated_request())
    props = _properties(tracker)
    if region in ("EU-West-1", "US"):
        assert props["region"] == region.lower()
    else:
        assert "region" not in props


@pytest.mark.parametrize(
    "inbound", [None, "Req_01.2-ab", "short", "bad id here", "a" * 129]
)
def test_same_request_id_across_middleware(tracker, inbound):
    request = _authenticated_request()
    if inbound is not None:
        request.META["HTTP_X_REQUEST_ID"] = inbound
    request.META["HTTP_X_AGENTCC_REQUEST_ID"] = "other-gateway-id"
    request.META["HTTP_X_CORRELATION_ID"] = "other-correlation-id"
    # An outer middleware may already have populated Django's cached headers.
    assert request.headers.get("X-Request-ID") == inbound
    seen = []

    def view(req):
        seen.append((get_contextvars()["request_id"], req.headers["X-Request-ID"]))
        return HttpResponse(headers={"x-agentcc-request-id": "other-gateway-id"})

    middleware = OriginCheckMiddleware(
        OTelContextMiddleware(CallbackRequestMiddleware(PostHogMiddleware(view)))
    )
    context = Context()
    response = context.run(middleware, request)
    request_id = response["X-Request-ID"]
    if inbound == "Req_01.2-ab":
        assert request_id == inbound
    else:
        generated = uuid.UUID(request_id)
        assert generated.version == 4 and generated.hex == request_id
    assert seen == [(request_id, request_id)]
    assert _properties(tracker)["request_id"] == request_id
    assert response["x-agentcc-request-id"] == "other-gateway-id"
    assert "request_id" not in context.run(get_contextvars)


@pytest.mark.parametrize("skip", ["anonymous", "excluded", "disabled"])
def test_uncaptured_requests_still_get_correlation(tracker, skip):
    request = RequestFactory().get("/health" if skip == "excluded" else "/api/")
    if skip != "anonymous":
        request.user = _authenticated_user()
    tracker.is_enabled = skip != "disabled"
    seen = []

    def view(req):
        seen.append(get_contextvars()["request_id"])
        return HttpResponse(status=503)

    context = Context()
    response = context.run(PostHogMiddleware(view), request)
    assert seen == [response["X-Request-ID"]]
    assert "request_id" not in context.run(get_contextvars)
    tracker.capture.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("inbound", ["Req_01.2-ab", None])
@override_settings(MIDDLEWARE=DEPLOYED_MIDDLEWARE, STARTUP_SCHEMA_GUARD_ENABLED=False)
def test_health_slash_redirect_preserves_request_id(tracker, inbound):
    headers = {"X-Request-ID": inbound} if inbound is not None else {}
    response = Client().get("/health", headers=headers, follow=False)

    assert response.status_code == 301
    assert response["Location"] == "/health/"
    request_id = response["X-Request-ID"]
    assert request_id == response.wsgi_request.headers["X-Request-ID"]
    if inbound is not None:
        assert request_id == inbound
    else:
        generated = uuid.UUID(request_id)
        assert generated.version == 4 and generated.hex == request_id
    tracker.capture.assert_not_called()


def test_drf_error_detail_yields_only_its_machine_code(tracker):
    response = exception_handler(PermissionDenied(_PRIVATE), {})
    PostHogMiddleware(lambda r: response)(_authenticated_request())
    props = _properties(tracker)
    assert props["error_code"] == "permission_denied"
    assert "exception_class" not in props


def test_configured_handler_upper_case_code_is_captured(tracker):
    # Through the app's configured DRF exception handler and public envelope.
    class EntitlementDenied(APIException):
        status_code = 402
        default_code = "ENTITLEMENT_DENIED"
        default_detail = _PRIVATE

    response = custom_exception_handler(EntitlementDenied(), {})
    PostHogMiddleware(lambda r: response)(_authenticated_request())
    props = _properties(tracker)
    assert props["error_code"] == "ENTITLEMENT_DENIED"
    assert _PRIVATE not in json.dumps(props)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, {"code": "permission_denied"}, "permission_denied"),
        (503, {"error_code": "service.unavailable-1"}, "service.unavailable-1"),
        (402, {"error_code": "FREE_TIER_LIMIT"}, "FREE_TIER_LIMIT"),
        (400, {"code": "not a token", "error_code": "x" * 65}, None),
        (400, {"detail": {"code": _PRIVATE}}, None),
        (200, {"code": "not_an_error"}, None),
    ],
)
def test_json_code_is_top_level_bounded_and_only_on_errors(
    tracker, status, body, expected
):
    response = JsonResponse({**body, "message": _PRIVATE}, status=status)
    PostHogMiddleware(lambda r: response)(_authenticated_request())
    props = _properties(tracker)
    if expected is None:
        assert "error_code" not in props
    else:
        assert props["error_code"] == expected
    assert "exception_class" not in props


def test_streaming_error_is_not_consumed(tracker):
    def stream():
        pytest.fail("analytics consumed the stream")
        yield b""

    response = StreamingHttpResponse(
        stream(), status=400, content_type="application/json"
    )
    assert PostHogMiddleware(lambda r: response)(_authenticated_request()) is response
    assert "error_code" not in _properties(tracker)


def _unhandled(request):
    request.user = _authenticated_user()
    raise RuntimeError(_PRIVATE)


def handler500(request):
    return HttpResponse(_PRIVATE, status=500)


urlpatterns = [path("unhandled/", _unhandled)]


@override_settings(
    ROOT_URLCONF=__name__,
    MIDDLEWARE=["tfc.middleware.posthog_middleware.PostHogMiddleware"],
    DEBUG=False,
    DEBUG_PROPAGATE_EXCEPTIONS=False,
    ALLOWED_HOSTS=["testserver"],
)
def test_unhandled_view_exception_records_class_not_message(tracker):
    response = Client(raise_request_exception=False).get("/unhandled/")
    assert response.status_code == 500
    props = _properties(tracker)
    assert props["request_id"] == response["X-Request-ID"]
    assert props["exception_class"] == "RuntimeError"
    assert "error_code" not in props
