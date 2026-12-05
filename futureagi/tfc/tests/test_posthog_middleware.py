"""PostHogMiddleware keys api_request events by the same id as the frontend.

The frontend calls ``posthog.identify(user.id)``; if the backend used the
email instead, api_request and $pageview would land on two separate persons.
Unauthenticated 401/403 responses go to a separate, anonymous
``api_request_rejected`` event with no user, organisation, credential, raw
path or query data; ``api_request`` itself is unchanged.

No database or network needed.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory

from tfc.middleware.posthog_middleware import PostHogMiddleware


def _authenticated_user():
    user = MagicMock()
    user.id = uuid.uuid4()
    user.email = "lead@example.com"
    user.is_authenticated = True
    user.organization = None
    user.organization_id = "org-1"
    user.default_workspace_id = "ws-1"
    return user


def test_api_request_distinct_id_is_the_user_id_not_the_email(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    user = _authenticated_user()
    request = RequestFactory().get("/model-hub/datasets/")
    request.user = user

    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: HttpResponse("ok"))
        middleware._tracker = PostHogTracker()
        middleware._capture_api_event(request, HttpResponse("ok"), 12.5)

    client.return_value.capture.assert_called_once()
    call = client.return_value.capture.call_args
    assert call.args[0] == "api_request"
    assert call.kwargs["distinct_id"] == str(user.id)
    assert call.kwargs["distinct_id"] != user.email
    assert call.kwargs["groups"] == {"organization": "org-1", "workspace": "ws-1"}
    assert call.kwargs["properties"]["path"] == "/model-hub/datasets/"


# --- Unauthenticated 401/403: separate anonymous api_request_rejected event ---

FAKE_API_KEY = "fake-key-7f3c1e9a"
FAKE_SECRET_KEY = "fake-secret-0b84d2c6"
FAKE_TOKEN = "fake-jwt-5a6e9d71"
QUERY_MARKER = "qmarker-91c4"

REJECTED_KEYS = {
    "method",
    "route",
    "view_name",
    "url_name",
    "status_code",
    "duration_ms",
    "auth_scheme",
    "environment",
    "$process_person_profile",
}
FORBIDDEN_KEYS = {
    "path",
    "query_param_count",
    "content_type",
    "organization_id",
    "workspace_id",
    "user_id",
    "email",
    "ip",
    "$ip",
}


def _run_capture(monkeypatch, request, response, duration_ms=8.25):
    """Call _capture_api_event with a real tracker over a mocked client."""
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    monkeypatch.setenv("ENV_TYPE", "test-env")
    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: response)
        middleware._tracker = PostHogTracker()
        middleware._capture_api_event(request, response, duration_ms)
    return client.return_value.capture


def _anonymous_request(path, **headers):
    request = RequestFactory().get(path, **headers)
    request.user = AnonymousUser()
    return request


def _assert_rejected_shape(capture, status_code, auth_scheme):
    capture.assert_called_once()
    call = capture.call_args
    assert call.args[0] == "api_request_rejected"
    assert call.kwargs["distinct_id"] == "anonymous-api"
    assert call.kwargs["groups"] == {}
    props = call.kwargs["properties"]
    assert set(props) == REJECTED_KEYS
    assert not (set(props) & FORBIDDEN_KEYS)
    assert props["status_code"] == status_code
    assert props["auth_scheme"] == auth_scheme
    assert props["method"] == "GET"
    assert props["environment"] == "test-env"
    assert props["$process_person_profile"] is False
    # No credential material or query text anywhere in the call.
    rendered = repr(call)
    for secret in (FAKE_API_KEY, FAKE_SECRET_KEY, FAKE_TOKEN, QUERY_MARKER):
        assert secret not in rendered
    return props


def test_unauthenticated_401_sends_one_rejected_event_and_no_api_request(
    monkeypatch,
):
    request = _anonymous_request(
        f"/sdk/api/v1/get-evals/?token={QUERY_MARKER}",
        HTTP_X_API_KEY=FAKE_API_KEY,
        HTTP_X_SECRET_KEY=FAKE_SECRET_KEY,
    )
    capture = _run_capture(monkeypatch, request, HttpResponse(status=401))

    props = _assert_rejected_shape(capture, 401, "api_key")
    assert props["route"] == "unresolved"
    assert props["duration_ms"] == 8.25
    assert all(c.args[0] != "api_request" for c in capture.call_args_list)
    assert "/sdk/api/v1/get-evals/" not in repr(capture.call_args)


def test_unauthenticated_403_sends_one_rejected_event_with_bearer_hint(
    monkeypatch,
):
    request = _anonymous_request(
        "/accounts/user-info/", HTTP_AUTHORIZATION=f"Bearer {FAKE_TOKEN}"
    )
    capture = _run_capture(monkeypatch, request, HttpResponse(status=403))

    _assert_rejected_shape(capture, 403, "bearer")
    assert all(c.args[0] != "api_request" for c in capture.call_args_list)


def test_rejected_raw_authorization_value_is_bucketed_not_echoed(monkeypatch):
    # A bare token with no scheme prefix must not leak through the hint.
    request = _anonymous_request("/accounts/user-info/", HTTP_AUTHORIZATION=FAKE_TOKEN)
    capture = _run_capture(monkeypatch, request, HttpResponse(status=401))

    _assert_rejected_shape(capture, 401, "bearer")


def test_rejected_without_credentials_reports_no_auth_scheme(monkeypatch):
    request = RequestFactory().get("/sdk/api/v1/new-eval/")
    # No request.user at all is treated as unauthenticated.
    capture = _run_capture(monkeypatch, request, HttpResponse(status=401))

    _assert_rejected_shape(capture, 401, "none")


def test_rejected_route_is_the_resolved_template_not_the_raw_path(monkeypatch):
    raw_id = "3f2b9c1e-0000-4000-8000-00000000abcd"
    request = _anonymous_request(f"/model-hub/datasets/{raw_id}/")
    request.resolver_match = SimpleNamespace(
        route="model-hub/datasets/<uuid:dataset_id>/",
        view_name="dataset-detail",
        url_name="dataset-detail",
    )
    capture = _run_capture(monkeypatch, request, HttpResponse(status=403))

    props = _assert_rejected_shape(capture, 403, "none")
    assert props["route"] == "model-hub/datasets/<uuid:dataset_id>/"
    assert props["view_name"] == "dataset-detail"
    assert props["url_name"] == "dataset-detail"
    assert raw_id not in repr(capture.call_args)


def test_query_string_never_reaches_posthog_through_the_middleware(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    request = _anonymous_request(
        f"/sdk/api/v1/get-evals/?api_key={QUERY_MARKER}&secret={QUERY_MARKER}",
        HTTP_X_API_KEY=FAKE_API_KEY,
    )
    with patch("tfc.deployment_telemetry.events.record_request_event"):
        with patch("analytics.posthog_util.Posthog") as client:
            middleware = PostHogMiddleware(lambda r: HttpResponse(status=401))
            middleware._tracker = PostHogTracker()
            response = middleware(request)

    assert response.status_code == 401
    capture = client.return_value.capture
    capture.assert_called_once()
    assert capture.call_args.args[0] == "api_request_rejected"
    assert QUERY_MARKER not in repr(capture.call_args)
    assert FAKE_API_KEY not in repr(capture.call_args)


def test_unauthenticated_200_and_404_send_nothing(monkeypatch):
    for status in (200, 404):
        request = _anonymous_request(
            "/sdk/api/v1/get-evals/", HTTP_X_API_KEY=FAKE_API_KEY
        )
        capture = _run_capture(monkeypatch, request, HttpResponse(status=status))
        capture.assert_not_called()


def test_authenticated_200_api_request_is_unchanged(monkeypatch):
    user = _authenticated_user()
    request = RequestFactory().get("/model-hub/datasets/")
    request.user = user
    response = HttpResponse("ok", content_type="application/json")

    capture = _run_capture(monkeypatch, request, response, duration_ms=12.5)

    capture.assert_called_once()
    call = capture.call_args
    assert call.args[0] == "api_request"
    assert call.kwargs["distinct_id"] == str(user.id)
    assert call.kwargs["groups"] == {"organization": "org-1", "workspace": "ws-1"}
    assert call.kwargs["properties"] == {
        "method": "GET",
        "path": "/model-hub/datasets/",
        "status_code": 200,
        "duration_ms": 12.5,
        "content_type": "application/json",
        "environment": "test-env",
        "organization_id": "org-1",
        "workspace_id": "ws-1",
    }


def test_authenticated_401_stays_on_api_request(monkeypatch):
    user = _authenticated_user()
    request = RequestFactory().get("/model-hub/datasets/")
    request.user = user

    capture = _run_capture(monkeypatch, request, HttpResponse(status=401))

    capture.assert_called_once()
    assert capture.call_args.args[0] == "api_request"
    assert capture.call_args.kwargs["properties"]["status_code"] == 401
