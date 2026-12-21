"""PostHogMiddleware keys api_request events by the same id as the frontend.

The frontend calls ``posthog.identify(user.id)``; if the backend used the
email instead, api_request and $pageview would land on two separate persons.
Unauthenticated 401/403 responses go to a separate, anonymous
``api_request_rejected`` event with no user, organisation, credential, raw
path or query data; ``api_request`` itself is unchanged. Rejected events are
rate-limited per (route template, status code) and report how many were
dropped since the last one sent.

No database or network needed.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from tfc.middleware.posthog_middleware import (
    PostHogMiddleware,
    RejectedEventLimiter,
    _canonical_method,
)
from tfc.middleware.workspace_context import workspace_context


@pytest.fixture(autouse=True)
def _enable_analytics_for_middleware_tests(monkeypatch):
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "true")
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)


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
    # Analytics on, whatever off switch the shell or CI exports.
    for name in (
        "DO_NOT_TRACK",
        "FUTURE_AGI_TELEMETRY_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "true")
    user = _authenticated_user()
    request = RequestFactory().get("/model-hub/datasets/")
    request.user = user

    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: HttpResponse("ok"))
        middleware._tracker = PostHogTracker()
        with workspace_context(None, organization=SimpleNamespace(id="other-org")):
            middleware._capture_api_event(request, HttpResponse("ok"), 12.5)

    client.return_value.capture.assert_called_once()
    call = client.return_value.capture.call_args
    assert call.args[0] == "api_request"
    assert call.kwargs["distinct_id"] == str(user.id)
    assert call.kwargs["distinct_id"] != user.email
    assert call.kwargs["groups"] == {}
    assert call.kwargs["properties"]["path"] == "/model-hub/datasets/"


class _ScopedAuthentication(APIKeyAuthentication):
    def authenticate(self, request):
        user = _authenticated_user()
        self._set_workspace_context(request, user)
        return user, None


class _ScopedView(APIView):
    authentication_classes = [_ScopedAuthentication]
    permission_classes = []
    throttle_classes = []

    def get(self, request, outcome):
        if outcome == "exception":
            raise RuntimeError("test view failed")
        if outcome == "nested":
            org = SimpleNamespace(id="inner-org")
            workspace = SimpleNamespace(id="inner-workspace", organization_id=org.id)
            with workspace_context(workspace, organization=org):
                return HttpResponse(status=200)
        return HttpResponse(status=400)


urlpatterns = [path("scoped/<str:outcome>/", _ScopedView.as_view())]


@pytest.mark.parametrize(
    ("outcome", "workspace_org", "status"),
    [
        ("response", "org-2", 400),
        ("response", None, 400),
        ("response", "org-3", 400),
        pytest.param("exception", "org-2", 500, id="uncaught-exception"),
        pytest.param("nested", "org-2", 200, id="nested-workspace-context"),
    ],
)
@override_settings(
    ROOT_URLCONF=__name__,
    DEBUG=False,
    MIDDLEWARE=[
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        "tfc.middleware.posthog_middleware.PostHogMiddleware",
    ],
)
def test_api_request_groups_use_authenticated_scope(outcome, workspace_org, status):
    organization = SimpleNamespace(id="org-2")
    workspace_id = uuid.uuid4()
    workspace = (
        SimpleNamespace(id=workspace_id, organization_id=workspace_org)
        if workspace_org is not None
        else None
    )
    with (
        patch.object(
            APIKeyAuthentication, "_resolve_organization", return_value=organization
        ),
        patch.object(
            APIKeyAuthentication, "_get_requested_workspace", return_value=workspace
        ),
        patch.object(
            APIKeyAuthentication, "_get_user_default_workspace", return_value=None
        ),
        patch(
            "ee.usage.middleware.rate_limit.check_org_api_rate_limit",
            return_value=None,
        ),
        patch("tfc.deployment_telemetry.events.record_request_event"),
        patch("analytics.posthog_util.posthog_tracker", is_enabled=True) as tracker,
    ):
        response = Client(raise_request_exception=False).get(f"/scoped/{outcome}/")

    assert response.status_code == status
    if outcome == "exception":
        assert isinstance(response.exc_info[1], RuntimeError)
    tracker.capture.assert_called_once()
    event = tracker.capture.call_args.kwargs
    assert event["properties"]["status_code"] == status
    assert event["groups"]["organization"] == organization.id
    assert event["properties"]["organization_id"] == organization.id
    if workspace_org == organization.id:
        assert event["groups"]["workspace"] == str(workspace_id)
        assert event["properties"]["workspace_id"] == str(workspace_id)
    else:
        assert "workspace" not in event["groups"]
        assert "workspace_id" not in event["properties"]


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
    "suppressed_since_last",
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
    assert props["suppressed_since_last"] == 0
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
    # Authentication binds the organization and workspace it checked.
    request._authenticated_request_scope = (
        SimpleNamespace(id="org-1"),
        SimpleNamespace(id="ws-1", organization_id="org-1"),
    )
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
        "request_id": request.META["HTTP_X_REQUEST_ID"],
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


# --- Rate limit on api_request_rejected -------------------------------------


class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _routed_request(route, method="get"):
    request = getattr(RequestFactory(), method)(f"/x/{route}/")
    request.user = AnonymousUser()
    request.resolver_match = SimpleNamespace(
        route=route, view_name=route, url_name=route
    )
    return request


def _rejected_calls(capture):
    return [c for c in capture.call_args_list if c.args[0] == "api_request_rejected"]


def test_rejected_events_are_capped_per_key_and_report_suppressed(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    capacity, period = 5, 60.0
    clock = _FakeClock()
    response = HttpResponse(status=401)
    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: response)
        middleware._tracker = PostHogTracker()
        middleware._rejected_limiter = RejectedEventLimiter(
            capacity=capacity, period_s=period, max_keys=16, clock=clock
        )
        extra = 3
        for _ in range(capacity + extra):
            middleware._capture_api_event(_routed_request("r/a"), response, 1.0)
        capture = client.return_value.capture
        sent = _rejected_calls(capture)
        assert len(sent) == capacity
        assert all(c.kwargs["properties"]["suppressed_since_last"] == 0 for c in sent)

        # A full period refills the bucket; the next event carries the count.
        clock.advance(period)
        middleware._capture_api_event(_routed_request("r/a"), response, 1.0)
        sent = _rejected_calls(capture)
        assert len(sent) == capacity + 1
        assert sent[-1].kwargs["properties"]["suppressed_since_last"] == extra
        assert isinstance(sent[-1].kwargs["properties"]["suppressed_since_last"], int)

        # The count is reset once reported.
        middleware._capture_api_event(_routed_request("r/a"), response, 1.0)
        sent = _rejected_calls(capture)
        assert sent[-1].kwargs["properties"]["suppressed_since_last"] == 0


def test_rejected_cap_with_default_capacity(monkeypatch):
    from analytics.posthog_util import PostHogTracker
    from tfc.middleware.posthog_middleware import REJECTED_BUCKET_CAPACITY

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    clock = _FakeClock()
    response = HttpResponse(status=403)
    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: response)
        middleware._tracker = PostHogTracker()
        middleware._rejected_limiter = RejectedEventLimiter(clock=clock)
        for _ in range(REJECTED_BUCKET_CAPACITY + 1):
            middleware._capture_api_event(_routed_request("r/b"), response, 1.0)
        sent = _rejected_calls(client.return_value.capture)
    assert len(sent) == REJECTED_BUCKET_CAPACITY


def test_rejected_buckets_are_separate_per_route_and_status(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    clock = _FakeClock()
    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: HttpResponse(status=401))
        middleware._tracker = PostHogTracker()
        middleware._rejected_limiter = RejectedEventLimiter(
            capacity=2, period_s=60.0, max_keys=16, clock=clock
        )
        for route, status in (("r/a", 401), ("r/a", 403), ("r/b", 401)):
            for _ in range(5):
                middleware._capture_api_event(
                    _routed_request(route), HttpResponse(status=status), 1.0
                )
        sent = _rejected_calls(client.return_value.capture)

    keys = [
        (c.kwargs["properties"]["route"], c.kwargs["properties"]["status_code"])
        for c in sent
    ]
    assert keys.count(("r/a", 401)) == 2
    assert keys.count(("r/a", 403)) == 2
    assert keys.count(("r/b", 401)) == 2
    assert len(sent) == 6


def test_rejected_limiter_bounds_burst_across_rotating_routes_and_statuses():
    max_keys, capacity = 8, 3
    limiter = RejectedEventLimiter(
        capacity=capacity, period_s=60.0, max_keys=max_keys, clock=_FakeClock()
    )
    # Before any refill, even returning routes can spend only the initial tokens.
    sent = 0
    for _ in range(capacity + 2):
        for i in range(1000):
            for status in (401, 403):
                allowed, _ = limiter.acquire((f"route-{i}", status))
                sent += allowed
                assert len(limiter) <= max_keys
    assert len(limiter) == max_keys
    assert sent == max_keys * capacity + capacity


def test_rejected_limiter_keeps_resident_keys_and_pending_counts():
    clock = _FakeClock()
    limiter = RejectedEventLimiter(capacity=1, period_s=60.0, max_keys=2, clock=clock)
    a, b = ("r/a", 401), ("r/b", 403)
    assert limiter.acquire(a) == (True, 0)
    assert limiter.acquire(b) == (True, 0)
    assert limiter.acquire(a) == (False, 0)

    clock.advance(60.0)
    # Even with both resident buckets refilled, a new key uses overflow.
    assert limiter.acquire_key(("r/c", 401)) == (True, 0, "__overflow__")
    assert limiter.acquire_key(b) == (True, 0, b)
    assert limiter.acquire_key(a) == (True, 1, a)
    assert len(limiter) == 2


def test_rejected_overflow_events_are_labelled_and_report_suppressed(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    clock = _FakeClock()
    response = HttpResponse(status=401)
    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: response)
        middleware._tracker = PostHogTracker()
        middleware._rejected_limiter = RejectedEventLimiter(
            capacity=1, period_s=60.0, max_keys=1, clock=clock
        )
        capture = client.return_value.capture

        middleware._capture_api_event(_routed_request("r/a"), response, 1.0)
        middleware._capture_api_event(_routed_request("r/b"), response, 1.0)
        sent = _rejected_calls(capture)
        assert [c.kwargs["properties"]["route"] for c in sent] == [
            "r/a",
            "__overflow__",
        ]
        props = sent[-1].kwargs["properties"]
        assert set(props) == REJECTED_KEYS
        assert props["view_name"] == ""
        assert props["url_name"] == ""
        assert props["suppressed_since_last"] == 0

        # A different status has no separate overflow allowance.
        forbidden = HttpResponse(status=403)
        for route, reply in (("r/c", forbidden), ("r/d", response), ("r/e", forbidden)):
            middleware._capture_api_event(_routed_request(route), reply, 1.0)
        assert len(_rejected_calls(capture)) == 2

        clock.advance(60.0)
        middleware._capture_api_event(_routed_request("r/f"), forbidden, 1.0)
        sent = _rejected_calls(capture)
        assert len(sent) == 3
        props = sent[-1].kwargs["properties"]
        assert props["route"] == "__overflow__"
        assert props["status_code"] == 403
        assert props["suppressed_since_last"] == 3

        clock.advance(60.0)
        middleware._capture_api_event(_routed_request("r/b"), response, 1.0)
        sent = _rejected_calls(capture)
        assert len(sent) == 4
        assert sent[-1].kwargs["properties"]["suppressed_since_last"] == 0


def test_rejected_limiter_default_key_bound_over_first_period():
    from tfc.middleware.posthog_middleware import REJECTED_BUCKET_MAX_KEYS

    clock = _FakeClock()
    # With one token per bucket, no bucket regains a whole token before t=60.
    limiter = RejectedEventLimiter(capacity=1, period_s=60.0, clock=clock)
    sent = 0
    for elapsed in (0, 30, 29):
        clock.advance(elapsed)
        for i in range(REJECTED_BUCKET_MAX_KEYS * 3):
            allowed, _ = limiter.acquire((f"route-{i}", 401 if i % 2 else 403))
            sent += allowed
            assert len(limiter) <= REJECTED_BUCKET_MAX_KEYS
        assert sent == REJECTED_BUCKET_MAX_KEYS + 1
    assert len(limiter) == REJECTED_BUCKET_MAX_KEYS


def test_rejected_limiter_partial_refill():
    clock = _FakeClock()
    limiter = RejectedEventLimiter(capacity=2, period_s=60.0, max_keys=4, clock=clock)
    key = ("r/a", 401)
    assert limiter.acquire(key) == (True, 0)
    assert limiter.acquire(key) == (True, 0)
    assert limiter.acquire(key) == (False, 0)
    assert limiter.acquire(key) == (False, 0)
    # Half a period refills one token (2 per 60 s).
    clock.advance(30.0)
    assert limiter.acquire(key) == (True, 2)
    assert limiter.acquire(key) == (False, 0)


def test_canonical_method_mapping():
    for raw, expected in (
        ("GET", "GET"),
        ("get", "GET"),
        ("Post", "POST"),
        ("put", "PUT"),
        ("patch", "PATCH"),
        ("delete", "DELETE"),
        ("head", "HEAD"),
        ("options", "OPTIONS"),
        ("PROPFIND", "OTHER"),
        ("trace", "OTHER"),
        ("GÉT", "OTHER"),
        ("", "OTHER"),
        (None, "OTHER"),
    ):
        assert _canonical_method(raw) == expected


def test_rejected_event_reports_odd_method_as_other(monkeypatch):
    request = RequestFactory().generic("PROPFIND", "/sdk/api/v1/get-evals/")
    request.user = AnonymousUser()
    capture = _run_capture(monkeypatch, request, HttpResponse(status=401))

    capture.assert_called_once()
    assert capture.call_args.kwargs["properties"]["method"] == "OTHER"


def test_rejected_event_lowercase_method_is_canonical(monkeypatch):
    request = _anonymous_request("/sdk/api/v1/get-evals/")
    request.method = "patch"
    capture = _run_capture(monkeypatch, request, HttpResponse(status=401))

    capture.assert_called_once()
    assert capture.call_args.kwargs["properties"]["method"] == "PATCH"


def test_rejected_limiter_global_cap_bounds_wide_burst_across_routes():
    from tfc.middleware.posthog_middleware import (
        REJECTED_BUCKET_CAPACITY,
        REJECTED_BUCKET_MAX_KEYS,
        REJECTED_GLOBAL_CAPACITY,
    )

    clock = _FakeClock()
    limiter = RejectedEventLimiter(clock=clock)
    sent = 0
    for i in range(100):
        for _ in range(REJECTED_BUCKET_CAPACITY):
            allowed, _ = limiter.acquire((f"route-{i}", 401))
            sent += allowed

    assert sent == REJECTED_GLOBAL_CAPACITY
    assert sent < REJECTED_BUCKET_MAX_KEYS * REJECTED_BUCKET_CAPACITY


def test_rejected_limiter_global_cap_preserves_tokens_and_suppressed_counts():
    clock = _FakeClock()
    limiter = RejectedEventLimiter(
        capacity=2, period_s=60.0, max_keys=8, global_capacity=3, clock=clock
    )
    a, b, c = ("r/a", 401), ("r/b", 401), ("r/c", 403)

    assert limiter.acquire(a) == (True, 0)
    assert limiter.acquire(a) == (True, 0)
    # Per-key rejections on route A must not consume the remaining global token.
    assert limiter.acquire(a) == (False, 0)
    assert limiter.acquire(a) == (False, 0)

    # Route B can still spend the third global token.
    assert limiter.acquire(b) == (True, 0)
    # Global cap is now exhausted, so route C is suppressed without losing its key token.
    assert limiter.acquire(c) == (False, 0)

    # One-third of the period refills one global token (3 per 60 s).
    clock.advance(20.0)
    assert limiter.acquire(c) == (True, 1)
    assert limiter.acquire(c) == (False, 0)


def test_rejected_middleware_respects_global_cap_across_routes(monkeypatch):
    from analytics.posthog_util import PostHogTracker

    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    clock = _FakeClock()
    response = HttpResponse(status=401)
    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: response)
        middleware._tracker = PostHogTracker()
        middleware._rejected_limiter = RejectedEventLimiter(
            capacity=5, period_s=60.0, max_keys=10, global_capacity=3, clock=clock
        )
        for i in range(5):
            middleware._capture_api_event(_routed_request(f"r/{i}"), response, 1.0)
        sent = _rejected_calls(client.return_value.capture)

    assert len(sent) == 3
