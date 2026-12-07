"""PostHogMiddleware keys api_request events by the same id as the frontend.

The frontend calls ``posthog.identify(user.id)``; if the backend used the
email instead, api_request and $pageview would land on two separate persons.
No database or network needed.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from tfc.middleware.posthog_middleware import PostHogMiddleware
from tfc.middleware.workspace_context import workspace_context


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
